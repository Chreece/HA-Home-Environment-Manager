"""Native HA climate interface for each Manager equipment controller.

Standalone fans/humidity units retain their native source entities. Their
Manager climate interface advertises only FAN_ONLY/DRY/AUTO as appropriate,
not fictional heating/cooling or temperature targets.
"""
from __future__ import annotations

from .room_hubs import async_add_grouped_entities

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode, HVACAction
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError

from .equipment_entity import EquipmentEntity
from . import equipment_model as model
from .pid_math import finite, target_from_unit

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities):
    manager = entry.runtime_data
    async_add_grouped_entities(entry.runtime_data, async_add_entities, [ManagedClimate(manager, spec) for spec in model.specs(manager)])


class ManagedClimate(EquipmentEntity, ClimateEntity):
    """Room measurements, native capabilities and Manager-controlled presets."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_temperature_unit = UnitOfTemperature.CELSIUS  # HA 2026.10 compatibility.
    _enable_turn_on_off_backwards_compatibility = False
    # Keep full, current provenance for the dashboard and automations. The
    # report timestamps inside measurements change even at identical readings.
    # Record compact values and humidity control outcomes instead.
    _unrecorded_attributes = EquipmentEntity._unrecorded_attributes | frozenset({"measurements", "humidity_demand"})

    def __init__(self, manager, spec):
        self._equipment_init(manager, spec, "climate")

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._watch_native_updates()

    @property
    def _caps(self):
        # Retain only previously verified native capabilities while an
        # optional upstream switch intentionally removes appliance power.
        # This is read-only UI information, never native actuation consent.
        from .equipment_power_switch import verified_capabilities
        return verified_capabilities(self._manager.equipment, self._spec)

    @property
    def _state(self):
        cap = self._caps
        return self._manager.hass.states.get(cap.primary) if cap else None

    @property
    def available(self):
        state = self._state
        if (state is not None and state.state not in ("unknown", "unavailable")
                and self._manager.equipment._current_spec(self._spec)):
            return True
        cfg = self.controller_settings
        upstream = cfg.get("power_switch_entity")
        # The supervisory controller is present even if its intentionally
        # unpowered native appliance has never advertised its capabilities.
        # Availability is a read-only logical fact, not permission to issue
        # HVAC commands or an inference about hardware modes. The runtime
        # rechecks exclusive switch claims at every physical dispatch.
        if (not upstream or cfg.get("control_mode") == "existing"
                or not self._manager.equipment._ready
                or not self._manager.equipment._current_spec(self._spec)):
            return False
        from .equipment_power_switch import relay_identity
        return (relay_identity(self._manager.hass, self._spec, upstream) is not None
                and (outlet := self._manager.hass.states.get(upstream)) is not None
                and outlet.state in ("on", "off"))

    @property
    def hvac_modes(self):
        if self._caps:
            return [HVACMode(v) for v in self._caps.modes]
        # OFF describes an observed OFF supply, NOT a guessed physical DRY /
        # HEAT capability or permission to issue a native mode command.
        upstream = self.controller_settings.get("power_switch_entity")
        outlet = self._manager.hass.states.get(upstream) if upstream else None
        return [HVACMode.OFF] if self.available and outlet and outlet.state == "off" else []

    @property
    def _physical_hvac_mode(self):
        """Observed native output, not the independently selected controller mode."""
        cap, state = self._caps, self._state
        if cap is None or state is None or state.state in ("unknown", "unavailable"):
            return None
        if cap.domain == "climate":
            return HVACMode(state.state) if state.state in cap.modes else None
        if cap.domain in ("number", "input_number"):
            value = finite(state.state, 0, 100)
            if value is None:
                return None
            return HVACMode.OFF if value == 0 else HVACMode(
                next(v for v in cap.modes if v != "off")
            )
        return HVACMode.OFF if state.state == "off" else HVACMode(
            next(v for v in cap.modes if v != "off")
        )

    @property
    def hvac_mode(self):
        """Supervisory intent: an idle thermostat remains armed, not OFF.

        HA's climate state denotes the selected controller mode. It must not
        mirror native appliance OFF during hysteresis, a PID OFF interval or
        a minimum-off safety hold. Only the existing/native passthrough mode
        deliberately mirrors physical hardware.

        Never invent heat/cool/dry capabilities: selected and evaluated modes
        must belong to this exact physical endpoint's advertised modes.
        """
        cap = self._caps
        if not self.available:
            return None
        if cap is None:
            # The external plug is physically OFF: show standby instead of
            # making the logical controller itself Unavailable. No native
            # feature, target, or HVAC direction is fabricated.
            upstream = self.controller_settings.get("power_switch_entity")
            outlet = self._manager.hass.states.get(upstream) if upstream else None
            return HVACMode.OFF if outlet is not None and outlet.state == "off" else None
        settings = self.controller_settings
        method = settings["control_mode"]
        native_mode = self._physical_hvac_mode
        if method == "existing":
            return native_mode
        if method == "off":
            return HVACMode.OFF

        requested = settings.get("requested_mode")
        status = self._manager.equipment.statuses.get(self._spec.identifier, {})
        evaluated = status.get("mode") if isinstance(status, dict) else None
        # Automatic is selected from measured needs by the active controller;
        # PID preserves an explicit single-direction selection when supplied.
        if method in ("automatic", "pid") and evaluated in cap.modes and evaluated != "off":
            return HVACMode(evaluated)
        if method in ("manual", "pid", "automatic") and requested in cap.modes and requested != "off":
            return HVACMode(requested)
        if method in ("automatic", "pid"):
            # A DRY controller remains selected when its compressor is OFF
            # during deadband/startup dwell. Show supervisory intent, not a
            # misleading OFF for climate entities offering several modes.
            from .dry_mode import automatic_mode
            plan = model.plan_for(self._manager, self._spec)
            targets = model.targets(self._manager, self._spec, cap, settings, plan)
            measured = self._manager.equipment.measurements(self._spec, cap)
            room = model.room_config(self._manager, self._spec)
            preferred = automatic_mode(
                cap, self._state, measured, targets,
                dedicated_dry=room.get("dry_climate_entity") == cap.primary,
                pid=method == "pid",
            )
            # A calculated DRY mode is a genuine humidity-regulation
            # intention. Do not predeclare HEAT/COOL on a multi-mode unit
            # before its physical controller has selected that direction.
            if preferred == "dry" and preferred in cap.modes:
                return HVACMode.DRY
        if native_mode is not None and native_mode != HVACMode.OFF:
            return native_mode
        active = [mode for mode in cap.modes if mode != "off"]
        if method in ("automatic", "pid") and len(active) == 1:
            return HVACMode(active[0])
        # A multichannel device with no selected/evaluated direction cannot
        # claim to be heating/cooling while the direction is still unknown.
        return HVACMode.OFF

    @property
    def hvac_action(self):
        state, cap = self._state, self._caps
        if state is None or cap is None or state.state in ("unknown", "unavailable"):
            # No fictitious native heating/drying. An armed upstream-powered
            # controller can, however, report idle when its supply is OFF.
            upstream = self.controller_settings.get("power_switch_entity")
            outlet = self._manager.hass.states.get(upstream) if upstream else None
            return (HVACAction.IDLE if self.available and outlet is not None
                    and outlet.state == "off" and self.hvac_mode != HVACMode.OFF
                    else None)
        selected = self.hvac_mode
        if selected is None:
            return None
        if selected == HVACMode.OFF:
            return HVACAction.OFF
        # Logical controller remains armed while the physical output is OFF:
        # HA climate must show IDLE, not OFF or fictitious heating/drying.
        if self._physical_hvac_mode == HVACMode.OFF:
            return HVACAction.IDLE
        if cap.domain == "climate":
            value = state.attributes.get("hvac_action")
            return HVACAction(value) if value in {item.value for item in HVACAction} else None
        if cap.domain == "fan":
            return HVACAction.FAN
        # Native humidifiers/dehumidifiers do not expose a reliable HVACAction.
        # Never turn an observed ON state into fabricated DRYING/HEATING.
        return None

    @property
    def supported_features(self):
        cap = self._caps
        if cap is None:
            return ClimateEntityFeature(0)
        result = ClimateEntityFeature.PRESET_MODE
        for allowed, feature in ((cap.temperature, ClimateEntityFeature.TARGET_TEMPERATURE),
                                 (cap.temperature_range, ClimateEntityFeature.TARGET_TEMPERATURE_RANGE),
                                 (cap.humidity, ClimateEntityFeature.TARGET_HUMIDITY),
                                 (bool(cap.fan_modes), ClimateEntityFeature.FAN_MODE),
                                 (bool(cap.swing_modes), ClimateEntityFeature.SWING_MODE),
                                 (bool(cap.swing_horizontal_modes), ClimateEntityFeature.SWING_HORIZONTAL_MODE)):
            if allowed:
                result |= feature
        if "off" in cap.modes:
            result |= ClimateEntityFeature.TURN_OFF | ClimateEntityFeature.TURN_ON
        return result

    @property
    def native_current_temperature(self):
        cap = self._caps
        return self._manager.equipment.measurements(self._spec, cap)["temperature"] if cap else None

    current_temperature = property(lambda self: self.native_current_temperature)

    @property
    def current_humidity(self):
        cap = self._caps
        if cap is not None and model.uses_mold_target(
            self._manager, self._spec, cap, self.controller_settings,
        ):
            demand = model.humidity_demand(
                self._manager, self._spec, cap, self.controller_settings,
                model.plan_for(self._manager, self._spec),
            )
            # This is the HEM control facade, not the physical appliance.
            # Its current and target values must use the same declared basis.
            # Missing calibration must not silently substitute room RH.
            return (finite(demand.get("control_measurement"), 0, 100)
                    if demand.get("target_ready") is True else None)
        return self._manager.equipment.measurements(self._spec, cap)["humidity"] if cap else None

    def _target(self, kind):
        cap, state = self._caps, self._state
        if cap is None:
            return None
        cfg = self.controller_settings
        manual_native = (cfg["control_mode"] == "manual" and cfg["preset"] == "none"
                         and kind not in cfg.get("profile_targets", {}).get("manual", {}))
        if cfg["control_mode"] == "existing" or manual_native:
            if state is None or state.state in ("unknown", "unavailable"):
                return None
            key = {"heat": "target_temp_low", "cool": "target_temp_high", "humidity": "humidity"}[kind]
            value = state.attributes.get(key)
            if value is None and kind != "humidity":
                value = state.attributes.get("temperature")
            return finite(value, 0, 100) if kind == "humidity" else target_from_unit(value, state.attributes.get("temperature_unit", "°C"))
        saved_mold_target = kind == "humidity" and model.uses_mold_target(
            self._manager, self._spec, cap, cfg,
        )
        values = model.targets(
            self._manager, self._spec, cap, cfg,
            model.plan_for(self._manager, self._spec),
            **({"mold_protection": False} if saved_mold_target else {}),
        )
        return values[kind]

    def _overview_targets(self, cap, cfg, plan, humidity, fan_role):
        """Active profile goals, in the same units as the summary measurements."""
        mode = cfg["control_mode"]
        if cap is None or mode == "off":
            return {}
        goals = {}
        if cap.temperature or cap.temperature_range:
            thermal = ("heat", "cool") if {"auto", "heat_cool"}.intersection(cap.modes) else (
                key for key in ("heat", "cool") if key in cap.modes)
            if mode in ("existing", "manual"):
                goals.update((key, self._target(key)) for key in thermal)
            else:
                targets = model.targets(self._manager, self._spec, cap, cfg, plan, mold_protection=False)
                goals.update((key, targets.get(key)) for key in thermal)
        if cap.humidity:
            if humidity.get("target_basis") == "mold_surface_rh":
                goals["mold"] = humidity.get("control_target")
            else:
                goals["humidity"] = (self._target("humidity") if mode in ("manual", "existing")
                                     else humidity.get("effective_humidity_target"))
        if mode in ("automatic", "pid") and fan_role in ("extraction", "filtration"):
            thresholds = plan.get("air_actions", {}).get("thresholds", {})
            if fan_role == "extraction":
                goals["co2"] = thresholds.get("co2_operational_ppm")
            else:
                goals["pm25"] = thresholds.get("pm25_short_term_action_ug_m3")
        return {key: value for key, value in goals.items() if value is not None}

    @property
    def native_target_temperature(self):
        cap = self._caps
        if cap is None or not cap.temperature:
            return None
        mode = self.controller_settings.get("requested_mode") or self.hvac_mode
        return self._target("cool" if mode == "cool" else "heat")

    target_temperature = property(lambda self: self.native_target_temperature)
    native_target_temperature_low = property(lambda self: self._target("heat") if self._caps and self._caps.temperature_range else None)
    native_target_temperature_high = property(lambda self: self._target("cool") if self._caps and self._caps.temperature_range else None)
    target_temperature_low = property(lambda self: self.native_target_temperature_low)
    target_temperature_high = property(lambda self: self.native_target_temperature_high)
    target_humidity = property(lambda self: self._target("humidity") if self._caps and self._caps.humidity else None)
    @property
    def min_temp(self):
        cap = self._caps
        return model.device_limits(self._manager, self._spec, cap)["temperature_min_limit"] if cap else 5

    @property
    def max_temp(self):
        cap = self._caps
        return model.device_limits(self._manager, self._spec, cap)["temperature_max_limit"] if cap else 35

    target_temperature_step = property(lambda self: self._caps.temp_step if self._caps else .5)

    @property
    def min_humidity(self):
        cap = self._caps
        return model.humidity_target_bounds(
            self._manager, self._spec, cap, self.controller_settings,
        )[0] if cap else 20

    @property
    def max_humidity(self):
        cap = self._caps
        return model.humidity_target_bounds(
            self._manager, self._spec, cap, self.controller_settings,
        )[1] if cap else 80
    preset_modes = property(lambda self: list(model.PRESETS))

    @property
    def preset_mode(self):
        """Show the *effective* profile, not the absent stored override.

        Physical climate, humidifier, fan, switch and numeric controllers all
        share this facade. For Automatic/PID, their current Home/Comfort/Away/
        Sleep/Eco targets come from the room's live evidence unless a user
        explicitly overrides the preset. The previous getter returned the
        stored override ('none') even while the device used Away targets.
        Existing/Manual/Off do not pretend to follow presence automatically.
        """
        settings = self.controller_settings
        selected = settings.get("preset", "none")
        if settings.get("control_mode") in ("automatic", "pid"):
            effective = model.profile_name(
                settings, model.plan_for(self._manager, self._spec))
            return effective if effective in model.PRESETS else "none"
        return selected if selected in model.PRESETS else "none"

    fan_modes = property(lambda self: list(self._caps.fan_modes) if self._caps else [])
    swing_modes = property(lambda self: list(self._caps.swing_modes) if self._caps else [])
    swing_horizontal_modes = property(lambda self: list(self._caps.swing_horizontal_modes) if self._caps else [])
    swing_mode = property(lambda self: self._state.attributes.get("swing_mode") if self._state else None)
    swing_horizontal_mode = property(lambda self: self._state.attributes.get("swing_horizontal_mode") if self._state else None)

    @property
    def fan_mode(self):
        cap = self._caps
        if cap is None or not cap.fan_entity:
            return None
        state = self._manager.hass.states.get(cap.fan_entity)
        key = "percentage" if cap.fan_percentage else "fan_mode" if cap.fan_entity.startswith("climate.") else "preset_mode"
        value = state.attributes.get(key) if state else None
        return str(round(value)) if isinstance(value, (float, int)) else value

    @property
    def extra_state_attributes(self):
        from .recorder_attributes import compact_measurements, compact_humidity_demand
        cap = self._caps
        cfg = self.controller_settings
        from .device_activation import resolved_fan_purpose
        from .operating_mode_catalog import operating_mode_ui_labels
        from .backend_text import presentation_languages
        locale = self._manager.settings.get("language", "auto")
        if locale == "auto":
            locale = getattr(getattr(self._manager.hass, "config", None), "language", "en")
        plan = model.plan_for(self._manager, self._spec)
        active = model.profile_name(cfg, plan)
        follows_presence = cfg["control_mode"] in ("automatic", "pid") and cfg["preset"] == "none"
        selected_mode = cfg.get("operating_mode")
        choose_mode = getattr(self._manager.equipment, "active_control_mode", None)
        if selected_mode is None and callable(choose_mode):
            selected_mode = choose_mode(self._spec)
        if cfg.get("requested_mode") == "off":
            selected_mode = None
        humidity_demand = (model.humidity_demand(self._manager, self._spec, cap, cfg, plan)
                           if cap is not None and cap.humidity else {})
        fan_role = resolved_fan_purpose(self._manager, self._spec, cap.primary if cap else None)
        measurements = self._manager.equipment.measurements(self._spec, cap) if cap else {}
        return {**super().extra_state_attributes, "control_mode": cfg["control_mode"],
                "supported_operating_modes": list(model.operating_modes(self._manager, self._spec)),
                "selected_operating_mode": selected_mode,
                "operating_mode_ui_labels": operating_mode_ui_labels(locale),
                "operating_mode_ui_labels_locales": {
                    language: operating_mode_ui_labels(language)
                    for language in presentation_languages(locale)
                },
                "humidity_demand": humidity_demand,
                "humidity_control_summary": compact_humidity_demand(humidity_demand),
                "target_basis": humidity_demand.get("target_basis"),
                "target_humidity_basis": humidity_demand.get("target_basis"),
                "requested_hvac_mode": cfg["requested_mode"],
                "active_profile": active,
                "preset_override": cfg["preset"],
                "effective_preset": self.preset_mode,
                "preset_source": ("automatic_presence" if follows_presence
                                  else "explicit_override" if cfg["preset"] != "none"
                                  else "not_automatically_managed"),
                "profile_home_status": plan.get("away", "unknown"),
                "profile_home_evidence": plan.get("away_evidence", "unknown"),
                "profile_room_occupancy": plan.get("occupancy", "unknown"),
                "profile_sleeping": plan.get("sleeping"),
                "physical_hvac_mode": self._physical_hvac_mode,
                "physical_source_state": self._state.state if self._state else "unavailable",
                # The exact native endpoint is exposed for the Lovelace link;
                # do not infer the target from a Manager climate entity name.
                "physical_primary_entity_id": cap.primary if cap else None,
                "resolved_fan_purpose": fan_role,
                "overview_targets": self._overview_targets(cap, cfg, plan, humidity_demand, fan_role),
                "controller_mode_selected": cfg["control_mode"] in ("automatic", "pid", "manual"),
                "upstream_power_switch": cfg.get("power_switch_entity"),
                "upstream_power_state": (self._manager.hass.states.get(cfg["power_switch_entity"]).state
                    if cfg.get("power_switch_entity") and
                    self._manager.hass.states.get(cfg["power_switch_entity"]) is not None else None),
                "power_control_commissioned": model.permission(self._manager, self._spec, cap)[1] if cap else False,
                "measurements": measurements,
                "measurement_values": compact_measurements(measurements)}

    async def async_set_hvac_mode(self, hvac_mode):
        mode = str(hvac_mode)
        if mode not in [str(v) for v in self.hvac_modes]:
            raise HomeAssistantError("Unsupported physical HVAC mode")
        # Each direction retains its own method. The runtime switches the
        # single physical owner after reconciling any previous command/dwell.
        await self._manager.equipment.async_request_mode(self._spec, mode)

    async def async_turn_off(self):
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_turn_on(self):
        cap = self._caps
        if cap is None:
            raise HomeAssistantError("Device unavailable")
        active = [m for m in cap.modes if m != "off"]
        # Never guess a compressor mode for a multi-mode device.
        previous = self.controller_settings.get("requested_mode")
        if previous not in active:
            if len(active) != 1:
                raise HomeAssistantError("Select an explicit supported HVAC mode")
            previous = active[0]
        await self.async_set_hvac_mode(previous)

    async def async_set_temperature(self, **kwargs):
        cap = self._caps
        if cap is None:
            raise HomeAssistantError("Device unavailable")
        values = {}
        if "temperature" in kwargs:
            if not cap.temperature:
                raise HomeAssistantError("This device has no temperature setpoint")
            mode = kwargs.get("hvac_mode") or self.controller_settings.get("requested_mode") or self.hvac_mode
            values["cool" if mode == "cool" else "heat"] = kwargs["temperature"]
        for key, target in (("target_temp_low", "heat"), ("target_temp_high", "cool")):
            if key in kwargs:
                if not cap.temperature_range:
                    raise HomeAssistantError("This device has no native temperature range")
                values[target] = kwargs[key]
        if not values:
            raise HomeAssistantError("No supported temperature target supplied")
        # Validate the complete edit before changing mode; never partial writes.
        if "hvac_mode" in kwargs and str(kwargs["hvac_mode"]) not in cap.modes:
            raise HomeAssistantError("Unsupported HVAC mode")
        await self._manager.equipment.async_set_targets(self._spec, values,
            mode=str(kwargs["hvac_mode"]) if "hvac_mode" in kwargs else None)

    async def async_set_humidity(self, humidity):
        if self._caps is None or not self._caps.humidity:
            raise HomeAssistantError("This device has no humidity target")
        await self._manager.equipment.async_set_targets(self._spec, {"humidity": humidity})

    async def _choice(self, key, value):
        changes = {key: value}
        cfg = self.controller_settings
        # A native choice takes over only an Existing controller. Manual,
        # automatic and PID retain their selected algorithm; target lookup
        # belongs in _target(), not the preset/swing command path.
        if cfg["control_mode"] == "existing":
            changes["control_mode"] = "manual"
        await self._manager.equipment.async_update(self._spec, changes)

    async def async_set_preset_mode(self, preset_mode):
        await self._choice("preset", preset_mode)

    async def async_set_fan_mode(self, fan_mode):
        await self._manager.equipment.async_set_fan(self._spec, fan_mode)

    async def async_set_swing_mode(self, swing_mode):
        await self._choice("swing_mode", swing_mode)

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode):
        await self._choice("swing_horizontal_mode", swing_horizontal_mode)
