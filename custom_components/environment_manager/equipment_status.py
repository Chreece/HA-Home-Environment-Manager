"""Read-only operational status on each managed physical controller device.

The managed climate facade reports the *selected supervisory HVAC mode*,
while keeping its actual physical source state in separate attributes. When
PID/Automatic is armed and the physical HVAC output is OFF, its climate action
is IDLE. This read-only sensor explains whether there is no demand, a
minimum-OFF hold, a missing input, or a safety pause. Neither entity can
bypass hardware safety decisions or write a physical HA service from status.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.helpers.entity import EntityCategory

from .controller_status_catalog import EQUIPMENT_SENSOR_STATUSES
from .equipment_entity import EquipmentEntity
from . import equipment_model as equipment


class ControllerStatusSensor(EquipmentEntity, SensorEntity):
    """Show the evaluated controller state beside its native climate facade."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = sorted(EQUIPMENT_SENSOR_STATUSES)
    _attr_icon = "mdi:information-outline"
    _attr_should_poll = False
    # These are live diagnostics, not historical control outcomes. Preserve
    # state, reason, targets, measured values, demand, effective gains,
    # physical states and actual calibration results in Recorder. Do not
    # remove these diagnostic fields from the live HA state or card.
    _unrecorded_attributes = frozenset({
        "native_target_attempt_budget",
        "readiness_remaining_seconds",
        "native_minimum_on_remaining_seconds",
        "native_minimum_off_remaining_seconds",
        "window_open_wait_remaining_seconds",
        "pid_pwm_next_window_seconds",
        "pid_pwm_phase_seconds",
        "pid_checkpoint_saved_at",
        "pid_performance_24h",
        "pid_learning_progress",
        "pid_learning_status",
        "pid_adaptive_status",
        "pid_review",
        "pid_passive_learning",
        "pid_fan_capacity_allocation",
        "pid_prepared_while_unpowered",
        "native_owned_power_elapsed_seconds",
        "native_startup_remaining_seconds",
        "native_resume_recovery",
        "upstream_on_elapsed_seconds",
        "upstream_off_elapsed_seconds",
        "upstream_minimum_on_remaining_seconds",
        "upstream_minimum_off_remaining_seconds",
        "upstream_idle_cooldown_remaining_seconds",
    })

    def __init__(self, manager: Any, spec: equipment.ManagedDevice) -> None:
        self._equipment_init(manager, spec, "control_status")

    @property
    def native_value(self) -> str:
        runtime = self._manager.equipment
        observed = runtime.statuses.get(self._spec.identifier, {})
        if isinstance(observed, dict) and isinstance(observed.get("status"), str):
            return (observed["status"] if observed["status"] in EQUIPMENT_SENSOR_STATUSES
                    else "unrecognized_status")
        mode = self.controller_settings.get("control_mode", "existing")
        if mode in ("existing", "off"):
            return mode
        if not getattr(runtime, "_active", False):
            return "inactive"
        if not getattr(runtime, "_ready", False):
            return "storage_unavailable"
        return "awaiting_evaluation"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        from .pid_math import finite
        from .pid_learning_status import (
            adaptive_snapshot, context_mode, snapshot as learning_snapshot,
        )
        from .pid_review import review_projection
        from .equipment_native_target import diagnostics as native_target_diagnostics
        runtime = self._manager.equipment
        cfg = self.controller_settings
        observed = runtime.statuses.get(self._spec.identifier, {})
        observed = observed if isinstance(observed, dict) else {}
        record = runtime.records.get(self._spec.identifier, {})
        record = record if isinstance(record, dict) else {}
        physical = {
            entity_id: (
                state.state if (state := self._manager.hass.states.get(entity_id))
                is not None else "unavailable"
            )
            for entity_id in self._spec.source_entities
        }
        native_cap = equipment.capabilities(self._manager, self._spec)
        primary = native_cap.primary if native_cap else (
            record.get("capabilities", {}).get("primary")
            if isinstance(record.get("capabilities"), dict) else None
        )
        primary = primary if primary in self._spec.source_entities else None
        now = runtime.clock()
        readiness_until = finite(observed.get("readiness_until"), 0, 1e13)
        next_window_at = finite(observed.get("pid_pwm_next_window_at"), 0, 1e13)
        next_evaluation_at = None
        if observed.get("status") == "controlling" and observed.get("pid_pwm_state") == "on_window":
            # Report only an existing binary PWM callback, not a nominal
            # period or an estimated switch time for native variable output.
            wake = getattr(runtime, "_pid_pwm_wakeups", {}).get(self._spec.identifier)
            if wake is not None and not wake[1].cancelled():
                deadline = finite(wake[0], 0, 1e13)
                if deadline is not None and deadline > now:
                    next_evaluation_at = deadline
        try:
            limits = (equipment.timing(self._manager, self._spec, native_cap)
                      if native_cap is not None else None)
        except (ValueError, TypeError, OverflowError):
            # Invalid persisted timing must remain diagnosable. Reading
            # status neither repairs it nor supplies a made-up safe limit.
            limits = None
        # HA may request a diagnostic state during partial setup, or an
        # external status consumer may expose only states.get (not async_all).
        # A read-only status must never crash setup or fabricate a room plan.
        # In the fully running integration, compute the real live room plan.
        environment = getattr(getattr(self._manager, "plan", None), "environment", {}) or {}
        area = environment.get(self._spec.area_id, {})
        plan = area.get("climate_plan", {}) if isinstance(area, dict) else {}
        plan = plan if isinstance(plan, dict) else {}
        if callable(getattr(self._manager.hass.states, "async_all", None)):
            # Household Sleep is a per-device opt-in; its target profile can
            # differ from another device sharing this same room. Use the same
            # live facts as control, including a just-crossed wake boundary.
            plan = equipment.plan_for(self._manager, self._spec)
        shared = plan.get("global_presence")
        if not isinstance(shared, dict):
            shared = self._manager.settings.get("occupancy_global") or {}
        sleep_id = shared.get("sleep_rooms_entity") if isinstance(shared, dict) else None
        sleep_source = self._manager.hass.states.get(sleep_id) if (
            isinstance(sleep_id, str) and sleep_id not in ("", "none")
        ) else None
        effective = equipment.profile_name(cfg, plan)
        pid_state = getattr(runtime, "_memory", {}).get(self._spec.identifier)
        pid_state = pid_state if isinstance(pid_state, tuple) and len(pid_state) == 3 else ()
        pid_signature = pid_state[0] if pid_state else None
        pid_signature = pid_signature if isinstance(pid_signature, tuple) else ()
        pid_anchor = pid_state[2] if pid_state else None
        cycle = cfg.get("cycle_seconds")
        phase_cycle = finite(observed.get("pid_pwm_effective_cycle_seconds"), .001, 86400) or cycle
        if (isinstance(pid_anchor, (float, int))
                and isinstance(phase_cycle, (float, int)) and phase_cycle > 0
                and 0 <= runtime.clock() - pid_anchor):
            pid_phase = round((runtime.clock() - pid_anchor) % phase_cycle, 1)
        else:
            pid_phase = None
        pid_wake = getattr(runtime, "_profile_wake", {}).get(self._spec.identifier)
        perf_tracker = getattr(runtime, "_pid_performance", {}).get(self._spec.identifier)
        learning_tracker = getattr(runtime, "_pid_passive_observers", {}).get(self._spec.identifier)
        perf = perf_tracker.snapshot() if perf_tracker is not None else None
        active_learning_mode = cfg.get("operating_mode") or cfg.get("requested_mode")
        learning = (learning_tracker.progress() if learning_tracker is not None
                    and context_mode(getattr(learning_tracker, "context", None)) == active_learning_mode
                    else None)
        saved_learning = record.get("pid_passive")
        saved_learning = saved_learning if isinstance(saved_learning, dict) else {}
        saved_summary = saved_learning.get("summary")
        saved_summary = saved_summary if isinstance(saved_summary, dict) else {}
        context_reader = getattr(runtime, "_pid_learning_context", None)
        live_learning_context = (context_reader(self._spec, cfg=cfg, cap=native_cap, plan=plan)
                                 if callable(context_reader) else None)
        if (live_learning_context is None
                or getattr(learning_tracker, "context", None) != live_learning_context):
            learning = None
        adaptive_reader = getattr(runtime, "_pid_adaptive_status", None)
        adaptive_payload = (adaptive_reader(self._spec, cfg=cfg, cap=native_cap, plan=plan)
                            if callable(adaptive_reader) else None)
        if isinstance(adaptive_payload, dict) and adaptive_payload.get("operating_mode"):
            active_learning_mode = adaptive_payload["operating_mode"]
        review = record.get("pid_passive_review")
        performance_review = (isinstance(review, dict)
                              and review.get("algorithm") == "performance_v1")
        review_context = (adaptive_payload.get("context")
                          if performance_review and isinstance(adaptive_payload, dict)
                          and adaptive_payload.get("context_verified") is True
                          else None if performance_review else live_learning_context)
        review_saved = record.get("pid_adaptive", {}) if performance_review else saved_learning
        review_mode = (review.get("operating_mode") or context_mode(review.get("context"))
                       if isinstance(review, dict) else None)
        review_cfg = cfg
        if performance_review and isinstance(adaptive_payload, dict):
            room = adaptive_payload.get("room_calibration")
            if isinstance(room, dict) and isinstance(room.get("applied"), dict):
                review_cfg = {**cfg, **room["applied"]}
        review = (review_projection(review, review_cfg, now, context=review_context,
                                    saved=review_saved)
                  if review_mode == active_learning_mode else {"state": "none"})
        if review_context is None and review.get("state") == "pending":
            # A missing sensor is not permanent proposal expiry. Keep the
            # stored review for recovery, but do not present unverified gains
            # as a proposal for the currently selected physical context.
            review = {"state": "none", "reason": "unsafe_or_invalid_observation",
                      "operating_mode": active_learning_mode}
        learning_status = learning_snapshot(
            cfg=cfg, domain=getattr(native_cap, "domain", None), record=record,
            progress=learning, observer_context=getattr(learning_tracker, "context", None),
            hold=getattr(runtime, "_pid_learning_holds", {}).get(self._spec.identifier),
            observed=observed, native_state=physical.get(primary),
            active=bool(getattr(runtime, "_active", False)),
            ready=bool(getattr(runtime, "_ready", False)), now=now,
            live_context=live_learning_context,
            state_lookup=self._manager.hass.states.get,
        )
        adaptive_status = None
        if callable(adaptive_reader):
            adaptive_status = adaptive_snapshot(
                cfg=cfg, payload=adaptive_payload,
            )
            # The old ledger is retained as history. It cannot describe the
            # active performance learner or impose its complete-cycle gates.
            learning_status = adaptive_status
            learning = None
        # Surface both pieces of an externally powered controller. The HA
        # native appliance may be unavailable precisely BECAUSE the supply
        # is OFF. Neither observation implies that the logical controller
        # is disabled or that an unsafe power command should be attempted.
        supply_id = cfg.get("power_switch_entity")
        upstream = record.get("upstream", {})
        upstream = upstream if isinstance(upstream, dict) else {}
        wake = upstream.get("native_wake")
        wake = wake if isinstance(wake, dict) else {}
        supply = self._manager.hass.states.get(supply_id) if (
            isinstance(supply_id, str) and supply_id) else None
        # Read-only timing diagnostics, O(1) in the cached physical record.
        # Do NOT read every device/recorder or schedule hardware commands.
        dwell = None
        on_elapsed = off_elapsed = on_remaining = off_remaining = None
        cooldown_remaining = None
        waiter = getattr(self._manager, "window_open_wait", None)
        wait_status = {"status": "window_wait_inactive", "remaining_seconds": 0}
        if waiter is not None and primary is not None:
            wait_status = waiter.status(self._spec.area_id, primary)
        if isinstance(supply_id, str) and supply_id:
            from .equipment_power_switch import (
                device_supply_dwell, supply_off_since,
            )
            dwell = device_supply_dwell(runtime, self._spec, cfg, native_cap)
            if supply is not None and dwell is not None:
                if supply.state == "on" and upstream.get("owned"):
                    started = upstream.get("on_at")
                    if isinstance(started, (int, float)) and 0 <= started <= now:
                        on_elapsed = round(now-started)
                        on_remaining = round(max(
                            0, max(
                                dwell[0],
                                finite(upstream.get("on_min_seconds"), 0, 86400) or 0
                            ) - on_elapsed
                        ))
                    idle_since = upstream.get("idle_since")
                    if (isinstance(idle_since, (int, float))
                            and 0 <= idle_since <= now):
                        cooldown_remaining = round(max(
                            0, (finite(cfg.get("power_switch_cooldown_seconds"),
                                       60, 86400) or 600)
                            - (now-idle_since)
                        ))
                elif supply.state == "off":
                    off_elapsed = round(max(
                        0, now-supply_off_since(upstream, supply, now)
                    ))
                    off_remaining = round(max(
                        0, max(
                            dwell[1],
                            finite(upstream.get("off_min_seconds"), 0, 86400) or 0
                        ) - off_elapsed
                    ))
        return {
            "area_id": self._spec.area_id,
            "controller_id": self._spec.identifier,
            "source_device_id": self._spec.source_device_id,
            "source_entity_ids": list(self._spec.source_entities),
            "status_code": observed.get("status"),
            "off_state_watchdog_mode": cfg.get("off_state_watchdog_mode", "monitor_recover"),
            "thermal_off_watchdog": observed.get("thermal_off_watchdog")
                or record.get("thermal_off_warning"),
            "status_reason_code": observed.get("reason"),
            "native_target_attempt_budget": native_target_diagnostics(runtime, self._spec),
            "readiness_until": readiness_until,
            "readiness_remaining_seconds": (
                round(max(0, readiness_until - now)) if readiness_until is not None
                else observed.get("readiness_remaining_seconds")
            ),
            "readiness_source_entity_ids": observed.get("readiness_source_entity_ids") or [],
            "unavailable_source_entity_ids": observed.get("unavailable_source_entity_ids") or [],
            "native_primary_entity_id": primary,
            "native_primary_state": physical.get(primary) if primary else None,
            "native_operating_limits": dict(zip(("min_on_seconds", "min_off_seconds", "max_on_seconds"), limits))
                if limits is not None else None,
            "native_minimum_on_remaining_seconds": observed.get("minimum_on_remaining_seconds"),
            "native_minimum_on_until": observed.get("minimum_on_until"),
            "native_minimum_off_remaining_seconds": observed.get("minimum_off_remaining_seconds"),
            "native_minimum_off_until": observed.get("minimum_off_until"),
            "window_open_wait": wait_status,
            "window_open_wait_remaining_seconds": observed.get("window_open_wait_remaining_seconds"),
            "window_open_wait_until": observed.get("window_open_wait_until"),
            "requested_temperature": observed.get("requested_temperature"),
            "native_mode": observed.get("native_mode"),
            "native_target_confirmed": observed.get("native_target_confirmed"),
            "control_method": cfg.get("control_mode", "existing"),
            "selected_preset": (effective if cfg.get("control_mode")
                                in ("automatic", "pid") else cfg.get("preset", "none")),
            "preset_override": cfg.get("preset", "none"),
            "effective_preset": effective,
            "home_presence_status": plan.get("away", "unknown"),
            "home_presence_reason": plan.get("away_evidence", "unknown"),
            "room_occupancy": plan.get("occupancy", "unknown"),
            "sleep_behavior": cfg.get("sleep_behavior", "normal"),
            "sleep_when_everyone_asleep": cfg.get("sleep_when_everyone_asleep") is True,
            "sleep_rooms_entity": sleep_id,
            "sleep_rooms_source_state": (sleep_source.state if sleep_source is not None
                                         else "not_configured" if sleep_id in (None, "", "none")
                                         else "unavailable"),
            "sleeping": plan.get("sleeping"),
            "sleep_evidence": plan.get("sleep_schedule_evidence"),
            "status_reason": observed.get("reason") or (
                observed.get("status") if observed.get("status") ==
                "sleep_room_evidence_unknown" else None),
            "last_evaluated_mode": observed.get("mode"),
            "demand_percent": observed.get("demand_percent"),
            "demand_reason": observed.get("demand_reason"),
            "demand_reason_label": observed.get("demand_reason_label"),
            "humidity_demand": observed.get("humidity_demand", {}),
            "selected_operating_mode": cfg.get("operating_mode"),
            "pid_target_reached": observed.get("pid_target_reached"),
            "pid_control_target": observed.get("pid_control_target"),
            "pid_control_measurement": observed.get("pid_control_measurement"),
            "pid_control_metric": observed.get("pid_control_metric"),
            "pid_control_parameters": {
                key: (pid_signature[index + 6] if len(pid_signature) == 12 and index < 3
                      else cfg.get(key))
                for index, key in enumerate(("kp", "ki", "kd", "sample_seconds", "cycle_seconds"))
            } if cfg.get("control_mode") == "pid" else None,
            "pid_pwm_state": observed.get("pid_pwm_state"),
            "pid_pwm_effective_cycle_seconds": observed.get(
                "pid_pwm_effective_cycle_seconds"
            ),
            "pid_pwm_next_window_seconds": observed.get(
                "pid_pwm_next_window_seconds") if next_window_at is None
                else round(max(0, next_window_at - now), 1),
            "pid_pwm_next_window_at": next_window_at,
            "pid_pwm_next_evaluation_at": next_evaluation_at,
            "pid_pwm_wait_reason": observed.get("pid_pwm_wait_reason"),
            "pid_pwm_last_confirmed_on_at": observed.get("pid_pwm_last_confirmed_on_at"),
            "pid_pwm_last_confirmed_off_at": observed.get("pid_pwm_last_confirmed_off_at"),
            "pid_effective_profile": pid_signature[3] if len(pid_signature) >= 4 else None,
            "pid_pwm_phase_seconds": pid_phase,
            "pid_pwm_cycle_seconds": cycle if cfg.get("control_mode") == "pid" else None,
            "pid_restart_recovery": record.get("pid_restart_status"),
            "pid_checkpoint_saved_at": (
                record["pid_checkpoint"].get("saved_at")
                if cfg.get("control_mode") == "pid"
                and isinstance(record.get("pid_checkpoint"), dict)
                else None
            ),
            "pid_comfort_wake_pending": bool(pid_wake),
            "pid_comfort_wake_until": pid_wake.get("until") if isinstance(pid_wake, dict) else None,
            # Session-only measured tracking performance. No energy claim
            # without a verified power meter, and no implied 24h coverage
            # when HA restarted or sensors were unavailable.
            "pid_performance_24h": (perf if cfg.get("control_mode")
                                   in ("pid", "automatic") else None),
            "pid_learning_progress": (learning if cfg.get("pid_calibration_method")
                                      in ("adaptive_suggest", "adaptive_auto")
                                      and cfg.get("control_mode") == "pid" else None),
            "pid_learning_status": learning_status,
            "pid_adaptive_status": adaptive_status,
            "pid_calibration_method": cfg.get("pid_calibration_method", "manual"),
            "pid_last_calibration": cfg.get("pid_last_calibration"),
            # Compatibility field derived from the one selected method.
            "pid_adaptation_mode": cfg.get("pid_adaptation_mode", "disabled"),
            "pid_review": {
                key: review.get(key)
                for key in ("state","algorithm","current","apply","recommended",
                            "confidence","valid_cycles","cycle_at","operating_mode",
                            "created_at","expires_at","reason","evidence_id","evidence_at")
            } if review
              else {"state":"none"},
            # Small read-only evidence summary. Raw measurements remain
            # bounded in memory and never inflate recorder attributes.
            "pid_passive_learning": (
                (saved_summary if context_mode(saved_learning.get("context"))
                 == active_learning_mode and live_learning_context is not None
                 and saved_learning.get("context") == live_learning_context else None)
                or {"status": "disabled" if cfg.get("pid_adaptation_mode") == "disabled"
                    else "collecting", "confidence": "insufficient",
                    "valid_cycles": 0, "required_for_auto": 5}
            ),
            "pid_fan_capacity_strategy": cfg.get("pid_fan_capacity_mode", "legacy"),
            "pid_fan_capacity_selected_direction": cfg.get("pid_fan_capacity_for_mode", "choose"),
            "pid_fan_capacity_calibrated_modes": sorted(cfg.get("pid_fan_capacity_models", {})),
            "pid_fan_capacity_allocation": getattr(runtime, "_fan_allocations", {}).get(
                self._spec.identifier),
            "pid_prepared_while_unpowered": getattr(
                runtime, "_pid_offline_previews", {}
            ).get(self._spec.identifier),
            "pid_output_strategy": (
                "continuous_percentage_fan" if (cap := equipment.capabilities(self._manager, self._spec))
                is not None and cap.domain == "fan" and cap.fan_percentage else
                "discrete_fan_stages" if cap is not None and cap.domain == "fan"
                and bool(cap.fan_modes) else
                "continuous_percentage_valve" if cap is not None
                and cap.domain in ("number", "input_number") else
                "binary_duty_cycle"
            ) if cfg.get("control_mode") == "pid" else "not_pid",
            "physical_entity_states": physical,
            "controller_owns_power": bool(record.get("power")),
            "native_owned_power_since": {
                entity: owned.get("since")
                for entity, owned in record.get("power", {}).items()
                if isinstance(owned, dict)
            },
            "native_owned_power_elapsed_seconds": {
                entity: round(max(0, runtime.clock()-owned["since"]))
                for entity, owned in record.get("power", {}).items()
                if isinstance(owned, dict)
                and isinstance(owned.get("since"), (int, float))
                and owned["since"] <= runtime.clock()
            },
            "restart_power_verification_pending": (
                record.get("restart_power_verification") is True
            ),
            "restart_recovery_blocked": record.get(
                "restart_recovery_blocked") is True,
            "paused_reason": record.get("paused"),
            # User-facing control preferences are ALWAYS writable. An
            # unresolved physical command only delays applying OUTPUT,
            # never the user's saved Automatic/PID or device settings.
            "settings_saved": observed.get("settings_saved") is True
                or isinstance(record.get("automatic_continue_requested"), dict)
                or isinstance(record.get("queued_power_switch"), dict),
            "automatic_recovery_requested": isinstance(
                record.get("automatic_continue_requested"), dict
            ),
            "automatic_recovery_mode": (
                record.get("automatic_continue_requested", {}).get("method")
                if isinstance(record.get("automatic_continue_requested"), dict)
                else None
            ),
            "queued_power_switch": (
                record.get("queued_power_switch", {}).get("requested")
                if isinstance(record.get("queued_power_switch"), dict) else None
            ),
            "queued_power_switch_pending": isinstance(
                record.get("queued_power_switch"), dict
            ),
            "recovery_detail": observed.get("recovery_detail"),
            "command_pending": bool(record.get("pending")),
            "native_command_attempts": (
                record["pending"].get("attempts")
                if isinstance(record.get("pending"), dict) else None
            ),
            "native_command_retries_completed": (
                max(0, record["pending"]["attempts"] - 1)
                if isinstance(record.get("pending"), dict)
                and type(record["pending"].get("attempts")) is int else None
            ),
            "native_startup_remaining_seconds": observed.get("startup_remaining_seconds"),
            "pid_demand_reserved_while_reconnecting": (
                observed.get("pid_demand_reserved") is True
            ),
            # Read-only, compact recovery guidance. No command payloads or
            # unbounded device histories are exposed in Recorder attributes.
            "native_resume_recovery": (
                runtime.resume_information(self._spec)
                if callable(getattr(runtime, "resume_information", None))
                else None
            ),
            "upstream_power_switch": supply_id,
            "upstream_power_state": supply.state if supply is not None else "unavailable",
            "upstream_owned_by_controller": upstream.get("owned") is True,
            "upstream_pending_command": (
                upstream.get("pending", {}).get("desired")
                if isinstance(upstream.get("pending"), dict) else None
            ),
            "upstream_command_attempts": (
                upstream["pending"].get("attempts")
                if isinstance(upstream.get("pending"), dict) else None
            ),
            "upstream_command_retries_completed": (
                max(0, upstream["pending"]["attempts"] - 1)
                if isinstance(upstream.get("pending"), dict)
                and type(upstream["pending"].get("attempts")) is int else None
            ),
            "upstream_pause_reason": upstream.get("paused"),
            "upstream_idle_since": upstream.get("idle_since"),
            "upstream_native_recovery_pending": bool(wake) and not wake.get("reconciled"),
            "upstream_native_reconnected": wake.get("reconciled") is True,
            "upstream_native_reconnected_mode": wake.get("native_state"),
            "upstream_native_off_credit_since": (
                wake.get("off_at") if wake.get("reconciled") is True
                and wake.get("native_state") == "off" else None
            ),
            "upstream_idle_cooldown_seconds": cfg.get(
                "power_switch_cooldown_seconds"
            ) if supply_id else None,
            "upstream_on_at": upstream.get("on_at"),
            "upstream_off_at": upstream.get("off_at"),
            "upstream_device_minimum_on_seconds": dwell[0] if dwell else None,
            "upstream_device_minimum_off_seconds": dwell[1] if dwell else None,
            "upstream_on_elapsed_seconds": on_elapsed,
            "upstream_off_elapsed_seconds": off_elapsed,
            "upstream_minimum_on_remaining_seconds": on_remaining,
            "upstream_minimum_off_remaining_seconds": off_remaining,
            "upstream_idle_cooldown_remaining_seconds": cooldown_remaining,
            "window_pause_enabled": cfg.get("pause_on_window_open", True),
            "announce_before_start": cfg.get("announce_before_start") is True,
            "window_open_timeout_minutes": cfg.get("window_open_timeout_minutes", 5),
            "window_policy": dict(getattr(runtime, "_window_policy_cache", {}).get(
                self._spec.identifier, {})),
            "sleep_pause_requested": (
                cfg.get("sleep_behavior") == "pause"
                and plan.get("sleeping") is True
            ),
            "previous_native_capabilities_cached": isinstance(
                record.get("capabilities"), dict),
            "native_sources_available": equipment.sources_available(
                self._manager, self._spec),
        }
