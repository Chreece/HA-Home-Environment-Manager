"""Home preparation and explicit room/controller maintenance actions."""
from __future__ import annotations

from .room_hubs import async_add_grouped_entities
from .settings_help import SettingsMetadata

from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory

from .const import CONF_AREAS, CONF_USE_MOLD, CONF_MOLD_ROOMS, DOMAIN, SIGNAL_UPDATED
from .mold_controls import async_recalculate_mold_factor


async def async_setup_entry(hass, entry, async_add_entities):
    settings = entry.runtime_data.settings
    manager = entry.runtime_data
    from . import equipment_model as equipment
    from .equipment_feature_registration import (
        pid_calibration_supported, registered_control, register_late_capabilities,
    )
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    from .device_hierarchy import configured_area_ids
    controllers = equipment.specs(manager)

    def native_calibration_buttons():
        result = []
        for spec in equipment.specs(manager):
            from .equipment_mode_entities import scoped_fields
            for mode, key in scoped_fields(manager, spec, "button"):
                if key == "pid_apply_calibration":
                    result.append(EquipmentCalibrationButton(manager, spec, operating_mode=mode))
                elif key == "pid_apply_fan_capacity":
                    result.append(EquipmentFanCapacityButton(manager, spec, operating_mode=mode))
                else:
                    result.append(EquipmentPIDReviewButton(
                        manager, spec, key.removeprefix("pid_review_"), operating_mode=mode,
                    ))
            if pid_calibration_supported(manager, registry, spec, platform="button"):
                result.append(EquipmentCalibrationButton(manager, spec))
                result.extend(
                    EquipmentPIDReviewButton(manager, spec, action)
                    for action in ("approve", "discard")
                )
            cap = equipment.capabilities(manager, spec)
            if (cap is not None and cap.domain in ("climate", "humidifier")
                    and cap.fan_modes and "pid" in equipment.control_modes(manager, spec)
                    or registered_control(registry, "button", spec,
                                          "pid_apply_fan_capacity")):
                result.append(EquipmentFanCapacityButton(manager, spec))
        return result

    buttons = [
        ArrivalPreparationButton(manager, "prepare"),
        ArrivalPreparationButton(manager, "cancel"),
        *(RoomPreparationButton(manager, area, cancel=cancel)
          for area in configured_area_ids(settings) for cancel in (False, True)),
        *(EquipmentResumeButton(manager, spec) for spec in controllers),
        *native_calibration_buttons(),
    ]
    async_add_grouped_entities(manager, async_add_entities, buttons)
    # The physical climate/humidity attributes may arrive after platform
    # forwarding. Register only newly qualified controls, never duplicate IDs.
    register_late_capabilities(
        hass, entry, async_add_entities, buttons, native_calibration_buttons,
    )
    if settings.get(CONF_USE_MOLD) is not True:
        return
    async_add_grouped_entities(entry.runtime_data, async_add_entities, [
        AreaMoldCalibrationButton(entry.runtime_data, entry.entry_id, area)
        for area in settings.get(CONF_AREAS, [])
        if isinstance(area, str)
    ])


class ArrivalPreparationButton(SettingsMetadata, ButtonEntity):
    """Deliberately start/renew or immediately cancel one home's preparation."""

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(self, manager, role):
        from .arrival_preparation import ENTITY_SUFFIXES
        self._manager, self._role = manager, role
        suffix = ENTITY_SUFFIXES[role][1]
        self._attr_translation_key = suffix
        self._attr_unique_id = f"{manager.entry.entry_id}_{suffix}"
        self._attr_device_info = {"identifiers": {(DOMAIN, manager.entry.entry_id)}}
        self._attr_icon = "mdi:home-clock" if role == "prepare" else "mdi:close-circle-outline"

    @property
    def available(self):
        preparation = self._manager.arrival_preparation
        if self._role == "cancel":
            return preparation.armed
        return preparation.snapshot()["can_start"]

    @property
    def extra_state_attributes(self):
        preparation = self._manager.arrival_preparation
        snapshot = preparation.snapshot()
        return {**super().extra_state_attributes,
                "arrival_preparation_role": self._role,
                "entry_id": self._manager.entry.entry_id,
                "active": preparation.armed,
                "expires_at": preparation.expires_at if preparation.armed else None,
                "timeout_minutes": preparation.timeout_minutes,
                "home_status": snapshot.get("home_status"),
                "home_evidence": snapshot.get("home_evidence"),
                "blocking_reason": snapshot.get("blocking_reason"),
                "blocking_sources": snapshot.get("blocking_sources", [])}

    async def async_press(self):
        preparation = self._manager.arrival_preparation
        if self._role == "prepare":
            await preparation.async_prepare()
        else:
            await preparation.async_cancel()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, f"{SIGNAL_UPDATED}_{self._manager.entry.entry_id}", self._update,
        ))

    @callback
    def _update(self):
        self.async_write_ha_state()


class RoomPreparationButton(ArrivalPreparationButton):
    """Start or cancel Comfort in one room through Home Assistant's native control permissions."""

    def __init__(self, manager, area, *, cancel=False):
        self._manager, self._area = manager, area
        self._cancel = cancel
        suffix = "cancel_prepare_room" if cancel else "prepare_room"
        entry_id = manager.entry.entry_id
        self._attr_unique_id = f"{entry_id}_area_{area}_{suffix}"
        self._attr_device_info = {"identifiers": {(DOMAIN, f"{entry_id}_area_{area}")}}
        self._attr_icon = "mdi:timer-cancel-outline" if cancel else "mdi:timer-outline"

    @property
    def name(self):
        from .room_preparation import words
        return words(self._manager, cancel=self._cancel)[0]

    @property
    def available(self):
        prep = self._manager.arrival_preparation
        return (prep._started and prep.rooms.enabled(self._area)
                and (not self._cancel or self._area in prep.rooms.requests))

    @property
    def extra_state_attributes(self):
        from .room_preparation import words
        prep = self._manager.arrival_preparation
        request = prep.rooms.requests.get(self._area)
        return {"room_preparation_area": self._area, "entry_id": prep.entry_id,
                "room_preparation_action": "cancel" if self._cancel else "prepare",
                "expires_at": request[0] if request else None,
                "configuration_help": words(self._manager)[1]}

    async def async_press(self):
        rooms = self._manager.arrival_preparation.rooms
        if self._cancel:
            rooms.cancel(self._area)
        else:
            rooms.start(self._area)


class AreaMoldCalibrationButton(SettingsMetadata, ButtonEntity):
    """Recalculate using fresh room/outside sensors and user-measured surface °C."""

    _attr_has_entity_name = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "area_recalculate_mold"
    _attr_icon = "mdi:calculator-variant-outline"

    def __init__(self, manager, entry_id, area):
        self._manager = manager
        self._area = area
        self._attr_unique_id = f"{entry_id}_area_{area}_mold_recalibrate"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{entry_id}_area_{area}")},
        }

    async def async_press(self):
        await async_recalculate_mold_factor(self._manager, self._area)

    @property
    def extra_state_attributes(self):
        rooms = self._manager.settings.get(CONF_MOLD_ROOMS, {})
        saved = rooms.get(self._area, {}) if isinstance(rooms, dict) else {}
        if not isinstance(saved, dict):
            saved = {}
        return {
            **super().extra_state_attributes,
            "calibration_factor": saved.get("calibration_factor"),
            "calibrated_at": saved.get("calibrated_at"),
            "indoor_temperature_entity": saved.get("indoor_temperature_entity"),
            "indoor_temperature_entities": saved.get("indoor_temperature_entities"),
            "outdoor_weather_entity": saved.get("outdoor_weather_entity"),
            "outdoor_weather_entities": saved.get("outdoor_weather_entities"),
            "calibrated_room_mean_c": saved.get("calibrated_indoor_c"),
            "calibrated_outdoor_mean_c": saved.get("calibrated_outdoor_c"),
            "measured_cold_surface_c": saved.get("critical_temperature_c"),
            "status": "calibrated" if saved.get("calibration_factor") is not None
                      else "needs_calibration",
        }


from .equipment_entity import EquipmentEntity


class EquipmentResumeButton(EquipmentEntity, ButtonEntity):
    """Explicitly choose Automatic/PID; no physical output is forced."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:play-circle-outline"

    def __init__(self, manager, spec):
        # Preserve the existing entity ID and automation subscriptions.
        self._equipment_init(manager, spec, "resume")

    @property
    def available(self):
        # A selected Automatic/PID algorithm is NOT proof that its physical
        # supervisor is active. Never hide the user's recovery request while
        # a native command, smart supply, or saved safety pause is unresolved.
        runtime = self._manager.equipment
        record = runtime.records.get(self._spec.identifier, {})
        upstream = record.get("upstream", {})
        upstream = upstream if isinstance(upstream, dict) else {}
        needs_recovery = bool(record.get("paused") or record.get("pending")
                              or record.get("unconfirmed_native_target")
                              or upstream.get("paused") or upstream.get("pending")
                              or record.get("automatic_continue_requested")
                              or (record.get("native_setpoint_stop")
                                  and getattr(runtime, "statuses", {}).get(
                                      self._spec.identifier, {}
                                  ).get("status") == "awaiting_evaluation"))
        return bool(getattr(runtime, "_ready", False)
                    and runtime._current_spec(self._spec)
                    and (needs_recovery
                         or self.controller_settings["control_mode"]
                            not in ("automatic", "pid")))

    @property
    def extra_state_attributes(self):
        cfg = self.controller_settings
        return {
            **super().extra_state_attributes,
            "controller_resume_role": "continue_automatic",
            "automatic_already_selected": (
                cfg["control_mode"] in ("automatic", "pid")
                and not self.available
            ),
            "automatic_recovery_requested": bool(
                self._manager.equipment.records.get(
                    self._spec.identifier, {}
                ).get("automatic_continue_requested")
            ),
            "native_resume_recovery": self._manager.equipment.resume_information(
                self._spec
            ),
        }

    async def async_press(self):
        await self._manager.equipment.async_continue_automatic(self._spec)


class EquipmentCalibrationButton(EquipmentEntity, ButtonEntity):
    """Apply a measured-model mathematical tune to one physical device.

    No step test, actuator pulse or service call occurs. Calibration requires
    known plant gain/time/delay and a physically OFF, reconciled controller.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:calculator-variant-outline"

    def __init__(self, manager, spec, *, operating_mode=None):
        self._equipment_init(manager, spec, "pid_apply_calibration", operating_mode=operating_mode)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._watch_native_updates()

    @property
    def available(self):
        cfg = self.controller_settings
        from . import equipment_model as equipment
        methods = (equipment.mode_control_modes(self._manager, self._spec, self._operating_mode)
                   if getattr(self, "_operating_mode", None)
                   else equipment.control_modes(self._manager, self._spec))
        return (cfg["control_mode"] == "pid"
                and cfg["pid_calibration_method"] in ("imc_lambda","cohen_coon")
                and equipment.capabilities(self._manager, self._spec) is not None
                and "pid" in methods)

    @property
    def extra_state_attributes(self):
        from . import equipment_model as model
        from .pid_calibration import tune
        result = {**super().extra_state_attributes,
                  "pid_calibration_role": "apply",
                  "calibration_method": self.controller_settings["pid_calibration_method"],
                  "manual_gains": {
                      key: self.controller_settings[key] for key in ("kp", "ki", "kd")
                  },
                  "measured_model": {
                      key: self.controller_settings[key] for key in model.PID_MODEL_FIELDS
                  },
                  "last_applied": self.controller_settings.get("pid_last_calibration")}
        if not self.available:
            result["calibration_status"] = "select_pid_and_nonmanual_method"
            return result
        try:
            calculated = tune(
                self.controller_settings["pid_calibration_method"],
                self.controller_settings,
                sample_seconds=self.controller_settings["sample_seconds"],
                constraints=model.NUMBER_FIELDS,
            )
        except ValueError as error:
            result["calibration_status"] = str(error)
        else:
            result["calibration_status"] = "ready_to_apply_when_physical_off"
            result["proposed_gains"] = {
                "kp": calculated.kp, "ki": calculated.ki, "kd": calculated.kd,
            }
        return result

    async def async_press(self):
        if getattr(self, "_operating_mode", None):
            await self._manager.equipment.async_apply_pid_calibration(
                self._spec, operating_mode=self._operating_mode,
            )
        else:
            await self._manager.equipment.async_apply_pid_calibration(self._spec)


class EquipmentPIDReviewButton(EquipmentEntity, ButtonEntity):
    """Approve or discard an exact persisted PID suggestion from Home Assistant.

    These are genuine HA button entities, not unsafe GET links in the
    persistent-notification Markdown. A second press cannot replay a
    previously consumed proposal.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, manager, spec, action, *, operating_mode=None):
        self._action = action
        self._equipment_init(manager, spec, f"pid_review_{action}", operating_mode=operating_mode)
        self._attr_icon = "mdi:check-circle-outline" if action == "approve" else "mdi:close-circle-outline"

    def _review(self):
        from . import equipment_model as equipment
        record = self._manager.equipment.records.get(self._spec.identifier, {})
        review = record.get("pid_passive_review")
        mode = getattr(self, "_operating_mode", None)
        if mode and ("pid" not in equipment.mode_control_modes(self._manager, self._spec, mode)
                     or not isinstance(review, dict) or review.get("operating_mode") != mode):
            return None
        return review

    def _review_status(self):
        """Read the same current-context lifecycle as the status sensor."""
        from .pid_review import review_projection
        runtime = self._manager.equipment
        cfg = self.controller_settings
        raw = self._review()
        record = runtime.records.get(self._spec.identifier, {})
        performance = isinstance(raw, dict) and raw.get("algorithm") == "performance_v1"
        saved = record.get("pid_adaptive" if performance else "pid_passive")
        saved = saved if isinstance(saved, dict) else {}
        reader = getattr(runtime, "_pid_adaptive_context" if performance else "_pid_learning_context", None)
        context = reader(self._spec, cfg=cfg) if callable(reader) else None
        if performance:
            reader = getattr(runtime, "_pid_adaptive_live_sample", None)
            sample = reader(self._spec, cfg=cfg) if callable(reader) else None
            if sample and sample.get("room_scope"):
                from .pid_room_gains import proof_settings
                cfg = proof_settings(cfg, sample)
        return raw, review_projection(raw, cfg, runtime.clock(), context=context,
                                      saved=saved), cfg, context

    @property
    def available(self):
        from .pid_review import can_discard, is_pending
        runtime = self._manager.equipment
        if not getattr(runtime, "_active", False) or not getattr(runtime, "_ready", False):
            return False
        raw, review, cfg, context = self._review_status()
        if self._action == "discard":
            # Expiry withdraws authority to apply, not the user's ability to
            # dismiss an old proposal. A reconciled application is consumed.
            return review.get("state") != "applied" and can_discard(raw)
        if (cfg.get("control_mode") != "pid"
                or cfg.get("pid_calibration_method") != "adaptive_suggest"
                or context is None or not is_pending(review)
                or not isinstance(review.get("apply"), dict)
                or not isinstance(review.get("current"), dict)):
            return False
        if review.get("algorithm") == "performance_v1":
            authorize = getattr(runtime, "_pid_adaptive_review_authorized", None)
            return bool(callable(authorize) and authorize(self._spec, review["id"]))
        authorize = getattr(runtime, "_pid_review_authorized", None)
        if not callable(authorize):
            return False
        # Reuse the read-only execution guard so enabled Approve also means
        # current physical OFF, permissions and recovery gates are satisfied.
        changes = {**review["apply"], "pid_last_calibration": {
            "method": "passive_approved_imc_lambda", "proposal_id": review["id"],
            "cycle_at": review.get("cycle_at"), "previous_gains": review["current"],
            "applied_gains": review["apply"],
            "operating_mode": review.get("operating_mode") or cfg.get("operating_mode")
                              or cfg.get("requested_mode"),
        }}
        return bool(authorize(self._spec, changes, review["id"], read_only=True))

    @property
    def extra_state_attributes(self):
        from .pid_review import is_pending
        _, review, _, _ = self._review_status()
        return {**super().extra_state_attributes,
                "pid_review_role": self._action,
                "review_state": review.get("state", "none"),
                "review_reason": review.get("reason"),
                "expires_at": review.get("expires_at"),
                "pending": is_pending(review),
                "current_gains": review.get("current") if is_pending(review) else None,
                "next_gains": review.get("apply") if is_pending(review) else None,
                "confidence": review.get("confidence") if is_pending(review) else None}

    async def async_press(self):
        from homeassistant.exceptions import HomeAssistantError
        kwargs = ({"operating_mode": self._operating_mode}
                  if getattr(self, "_operating_mode", None) else {})
        if not await self._manager.equipment.async_review_pid(
            self._spec, self._action, **kwargs,
        ):
            raise HomeAssistantError(
                "PID recommendation is no longer pending or cannot be safely applied"
            )


class EquipmentFanCapacityButton(EquipmentEntity, ButtonEntity):
    """Explicitly apply observed fan/output capacity; never start hardware."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:chart-bell-curve"

    def __init__(self, manager, spec, *, operating_mode=None):
        self._equipment_init(manager, spec, "pid_apply_fan_capacity", operating_mode=operating_mode)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._watch_native_updates()

    @property
    def available(self):
        from . import equipment_model as equipment
        cap = equipment.capabilities(self._manager, self._spec)
        mode = getattr(self, "_operating_mode", None)
        if mode:
            descriptor = equipment.mode_descriptor(self._manager, self._spec, mode)
            if not descriptor or "pid_fan_capacity_mode" not in descriptor.get("select_fields", ()):
                return False
        return bool(cap and cap.fan_modes and cap.domain in ("climate", "humidifier")
                    and self.controller_settings["control_mode"] == "pid")

    @property
    def extra_state_attributes(self):
        from . import equipment_model as equipment
        from .pid_fan_capacity import build_model
        attributes = {**super().extra_state_attributes,
            "pid_fan_capacity_role": "apply",
            "strategy": self.controller_settings["pid_fan_capacity_mode"],
            "direction": self.controller_settings["pid_fan_capacity_for_mode"],
            "saved_directions": sorted(self.controller_settings["pid_fan_capacity_models"]),
        }
        cap = equipment.capabilities(self._manager, self._spec)
        if not self.available or cap is None:
            attributes["calibration_status"] = "select_pid_and_supported_native_fan"
            return attributes
        try:
            if self.controller_settings["pid_fan_capacity_for_mode"] not in cap.modes or (
                    self.controller_settings["pid_fan_capacity_for_mode"] == "choose"):
                raise ValueError("select_native_heating_cooling_or_drying_direction")
            evidence = build_model(
                percentage=cap.fan_percentage, advertised_modes=cap.fan_modes,
                measured=self.controller_settings,
                min_speed=equipment.device_limits(
                    self._manager, self._spec, cap)["fan_min_percentage"],
            )
        except ValueError as error:
            attributes["calibration_status"] = str(error)
        else:
            attributes["calibration_status"] = "ready_to_apply_when_physical_off"
            attributes["relative_capacity_model"] = evidence
        return attributes

    async def async_press(self):
        if getattr(self, "_operating_mode", None):
            await self._manager.equipment.async_apply_fan_capacity(
                self._spec, operating_mode=self._operating_mode,
            )
        else:
            await self._manager.equipment.async_apply_fan_capacity(self._spec)
