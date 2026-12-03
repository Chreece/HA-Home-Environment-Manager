"""Event-driven observations and optional, rate-limited action delivery."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from time import monotonic, time
from types import MappingProxyType
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import (
    ANNOUNCE_COOLDOWN_SECONDS, ANNOUNCE_OPEN_STABLE_SECONDS, CONF_AREAS,
    CONF_EXCLUDED_WINDOWS, CONF_EXCLUDED_INDOOR,
    CONF_AUTO_NOTIFY, CONF_AUTO_TTS, CONF_HUB, CONF_LANGUAGE,
    CONF_REPEAT_MINUTES, DEFAULT_REPEAT_MINUTES, MAX_REPEAT_MINUTES,
    CONF_MEDIA_PLAYERS, CONF_NOTIFY_TARGETS, CONF_OUTDOOR,
    CONF_AI_AGENT,
    CONF_THRESHOLDS, CONF_TTS_ENGINE, CONF_WARNINGS, CONF_WEATHER,
    DEFAULT_THRESHOLDS, DOMAIN, SIGNAL_UPDATED, CONF_USE_MOLD, CONF_MOLD_ROOMS,
    CONF_ENVIRONMENT_GLOBAL, CONF_ENVIRONMENT_ROOMS, CONF_PID_ROOMS, CONF_CLIMATE_ROOMS,
    CONF_OCCUPANCY_GLOBAL,
)
from .ai_rewrite import DEFAULT_AGENT, ai_effectively_enabled, async_rewrite_announcement
from .hub_delivery import hub_available, make_hub_payload, async_submit_hub, async_system_notification
from .discovery import entity_area, reading, rooms, warning, weather, temperature_sensor_c
from .mold import estimate_mold_for_room, rh_fallback_for_room
from .environment import build_environment
from .environment_history import EnvironmentHistory
from .climate_pid import ClimatePidCoordinator
from .climate_rooms import gather as climate_room_plan
from .climate_coordination import duplicate_owners, native_plan_hold_reason
from .climate_entry_ownership import cross_entry_collisions
from .climate_arbitration import room_coordination
from .climate_native import NativeClimateControl
from .climate_direct import DirectClimateControl
from .climate_humidity_native import HumiditySetpointControl
from .climate_humidity_power import HumidityPowerControl
from .climate_secondary_native import SecondaryClimateSetpoint
from .climate_air_actions import air_treatment_plan
from .climate_hvac_modes import native_air_mode_advice
from .climate_air_mode_native import NativeAirModeControl
from .climate_commissioning import report as climate_commissioning_report
from .climate_window import window_substitution, window_reason, window_cautions
from .climate_fan_native import RunningFanSpeedControl
from .climate_fan_power import FanPowerControl
from .equipment_runtime import EquipmentRuntime
from .equipment_model import legacy_settings as equipment_legacy_settings, claimed_sources
from .building_physics import moisture_potential
from .environment_extended import global_pollen, global_aqi
from .logic import Reading, Reason, Recommendation
from .logic import Plan, evaluate, verified_outdoor_pollution_sources
from .messages import announcement
from .languages import announcement_language
from .tts_languages import tts_language
from .away_windows import AwayWindowAlert, watched_entities
from .presence_continuity import PresenceContinuity
from .arrival_preparation import ArrivalPreparation, room_eligible
from .room_ventilation import RoomVentilationMonitor, has_indoor_air_sensor, thermal_targets
from .window_open_wait import WindowOpeningWait, pending_demands
from .window_close_cooldown import WindowCloseCooldown
from .lifecycle import is_running, is_stopping, create_background_task
from .notification_delivery import delivery_allowed, async_call_notification

_LOGGER = logging.getLogger(__name__)
STOP_TIMEOUT_SECONDS = 10.0
STOP_CANCEL_GRACE_SECONDS = 0.25
STARTUP_LOAD_CONCURRENCY = 4
REGISTRY_REFRESH_SECONDS = 0.75


class AirQualityManager:
    """One Home Assistant instance-wide decision engine."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._settings_cache: tuple[MappingProxyType, MappingProxyType, dict[str, Any]] | None = None
        self.plan = Plan("blocked", False, (), (), ())
        self._tracked: set[str] = set()
        self._unsubs: list[Any] = []
        self._source_refresh_handle = None
        self._registry_refresh_handle = None
        self._lifecycle_unsubs: list[Any] = []
        self._stop_listener_unsub: Any | None = None
        self._lifecycle_registered = False
        self._stopping = False
        self._shutdown_requested = False
        self._quiesce_failed = False
        self._stop_task: asyncio.Task[bool] | None = None
        self._stop_pending: set[asyncio.Task[Any]] = set()
        self._startup_tasks: set[asyncio.Task[Any]] = set()
        # Startup bursts are coalesced until HA is fully RUNNING.
        self._startup_refresh_pending = False
        self._wake_boundary = None
        self._wake_boundary_unsub = None
        # Timers are per room; unrelated sensor changes must not postpone
        # reminders in another room. Values are (action key, reason key).
        self._active_actions: dict[str, tuple[str, str]] = {}
        self._pending_unsubs: dict[str, Any] = {}
        self._repeat_unsubs: dict[str, Any] = {}
        self._sending_actions: dict[str, tuple[str, str]] = {}
        self._deferred_announcements: set[str] = set()
        self._last_sent: dict[str, float] = {}
        self._active = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._environment_history = EnvironmentHistory()
        self._environment_store: Any | None = None
        self._environment_restored = False
        self._environment_save_scheduled = False
        self._control_trend_specs: dict[str, Any] = {}
        self.away_windows = AwayWindowAlert(self)
        self.presence_continuity = PresenceContinuity(self.hass, self.entry.entry_id)
        self.arrival_preparation = ArrivalPreparation(self)
        self.ventilation = RoomVentilationMonitor()
        self.window_open_wait = WindowOpeningWait(self)
        self.window_close_cooldown = WindowCloseCooldown(self)
        self.equipment = EquipmentRuntime(self)
        from .device_faults import NativeDeviceFaultMonitor
        self.faults = NativeDeviceFaultMonitor(self)
        from .shade_cooling import ShadeCoolingController
        self.shading = ShadeCoolingController(self)
        self.pid = ClimatePidCoordinator(self.hass, self.entry.entry_id, report_changed=self._pid_updated)
        self.native_climate = NativeClimateControl(self.hass, self.entry.entry_id)
        self.direct_climate = DirectClimateControl(
            self.hass, self.entry.entry_id, changed=self._direct_climate_updated,
        )
        self.native_humidity = HumiditySetpointControl(
            self.hass,self.entry.entry_id,changed=self._humidity_updated,
        )
        self.humidity_power = HumidityPowerControl(
            self.hass,self.entry.entry_id,changed=self._humidity_power_updated,
        )
        self.secondary_climate = SecondaryClimateSetpoint(
            self.hass,self.entry.entry_id,changed=self._secondary_updated,
        )
        self.running_fans = RunningFanSpeedControl(
            self.hass,self.entry.entry_id,changed=self._fan_updated,
        )
        self.fan_power = FanPowerControl(
            self.hass,self.entry.entry_id,changed=self._fan_power_updated,
        )
        self.native_air_mode = NativeAirModeControl(
            self.hass,self.entry.entry_id,changed=self._air_mode_updated,
        )

    @property
    def settings(self) -> dict[str, Any]:
        """Merge once per HA config entry revision and give each caller its own dict."""
        data, options = self.entry.data, self.entry.options
        cached = self._settings_cache
        if cached is not None and cached[0] is data and cached[1] is options:
            return cached[2].copy()
        merged = {**data, **options}
        if isinstance(data, MappingProxyType) and isinstance(options, MappingProxyType):
            self._settings_cache = (data, options, merged)
            return merged.copy()
        self._settings_cache = None
        return merged

    @property
    def thresholds(self) -> dict[str, float]:
        overrides = self.settings.get(CONF_THRESHOLDS, {})
        return {**DEFAULT_THRESHOLDS, **overrides}

    @property
    def hub_available(self) -> bool:
        return hub_available(self.hass)

    def get_language(self, language: str | None) -> str:
        selected = self.settings.get(CONF_LANGUAGE, "auto") if language is None else language
        return announcement_language(self.hass, selected)

    @callback
    def _capture(self) -> Plan:
        config = self.settings
        from .freshness_policy import configured_limit
        max_age = configured_limit(self.thresholds, family="environment",
            minutes_key="max_age_minutes", mode_key="max_age_mode")
        from .discovery import is_pressure_sensor
        # Retired pressure selections stay in saved configuration but do not
        # create an unsupported/missing-air-data warning. Real pollutant
        # sources, including unavailable or removed sensors, remain evidence.
        selected_outdoor = {
            entity for entity in config.get(CONF_OUTDOOR, [])
            if not is_pressure_sensor(self.hass, entity)
        }
        monitored_areas = config.get(CONF_AREAS, [])
        by_area = config.get(CONF_EXCLUDED_INDOOR, {})
        if not isinstance(by_area, dict):
            by_area = {}
        excluded_indoor = {
            entity_id
            for area_id in monitored_areas
            for entity_id in by_area.get(area_id, [])
            if isinstance(entity_id, str) and entity_area(self.hass, entity_id) == area_id
        }
        selected_rooms = rooms(
            self.hass, monitored_areas, max_age,
            source_selections=config.get("room_sources"),
            excluded_entities=(
                selected_outdoor
                | set(config.get(CONF_EXCLUDED_WINDOWS, []))
                | excluded_indoor
            ),
        )
        current_weather = tuple(
            weather(self.hass, ent, max_age) for ent in config.get(CONF_WEATHER, [])
        )
        raw_rooms = selected_rooms  # Keep source RH before optional mold substitution.
        from .room_sources import room_temperature_evidence, selected as selected_room_sources
        mold_temperature_entities: set[str] = set()
        # Preserve the exact set of supported, included humidity sensors
        # before replacing them with the derived room mold indicator.
        humidity_entities = {
            item.entity_id for room in selected_rooms for item in room.readings
            if item.metric == "humidity"
        } if config.get(CONF_USE_MOLD, False) else set()
        if config.get(CONF_USE_MOLD, False):
            calibrations = config.get(CONF_MOLD_ROOMS, {})
            if not isinstance(calibrations, dict):
                calibrations = {}
            updated_rooms = []
            for room in selected_rooms:
                calibration = calibrations.get(room.area_id, {})
                if not isinstance(calibration, dict):
                    calibration = {}
                # A calibration factor is tied to the selected source set.
                # Changing a room or weather selection requires recalibration;
                # a temporarily offline source does not change that set.
                from .room_sources import selected
                current_temperature_ids = selected(config, room.area_id, "temperature")
                saved_temperature_ids = calibration.get("indoor_temperature_entities")
                saved_weather_ids = calibration.get("outdoor_weather_entities")
                weather_ids = config.get(CONF_WEATHER, [])
                selections_changed = (
                    (isinstance(saved_temperature_ids, list)
                     and current_temperature_ids is not None
                     and list(current_temperature_ids) != saved_temperature_ids)
                    or (isinstance(saved_weather_ids, list)
                        and isinstance(weather_ids, list)
                        and list(dict.fromkeys(weather_ids)) != saved_weather_ids)
                )
                if selections_changed:
                    calibration = dict(calibration)
                    calibration.pop("calibration_factor", None)
                sensor_id = calibration.get("indoor_temperature_entity")
                if isinstance(sensor_id, str):
                    mold_temperature_entities.add(sensor_id)
                # A manually pinned mold temperature keeps exact-source
                # authority. If there is no pin, use only the room's explicitly
                # selected current temperature sensor(s), not an invented one.
                indoor_c, _ = room_temperature_evidence(
                    self.hass, config, room.area_id,
                    pinned=sensor_id if isinstance(sensor_id, str) else None,
                    age_minutes=max_age,
                )
                mold_reading = estimate_mold_for_room(
                    room, indoor_c, current_weather, calibration,
                )
                # Prefer surface mold RH when calculable. If unavailable,
                # substitute exactly ONE averaged valid RH reading per room
                # (legacy indoor_humidity threshold). Keep the unavailable
                # mold reading for explicit calibration/source warnings. Put
                # RH fallback first so it is visible in compact room cards.
                fallback = rh_fallback_for_room(room, mold_reading)
                updated_rooms.append(replace(
                    room,
                    readings=(
                        ((fallback,) if fallback else ())
                        + tuple(r for r in room.readings if r.metric != "humidity")
                        + (mold_reading,)
                    ),
                ))
            selected_rooms = tuple(updated_rooms)
        self._tracked = (
            selected_outdoor
            | set(config.get(CONF_WEATHER, []))
            | set(config.get(CONF_WARNINGS, []))
            | mold_temperature_entities
            | humidity_entities
            | {window.entity_id for room in selected_rooms for window in room.windows}
            | {item.entity_id for room in selected_rooms for item in room.readings
               if item.metric != "mold"
               and not (item.details or {}).get("fallback_for_mold")}
        )
        self._tracked.update(watched_entities(self.hass, config))
        from .room_sources import selected, GROUPS
        for area in monitored_areas:
            for group in GROUPS:
                self._tracked.update(selected(config, area, group) or ())
        environment_global = config.get(CONF_ENVIRONMENT_GLOBAL, {})
        if not isinstance(environment_global, dict):
            environment_global = {}
        environment_rooms = config.get(CONF_ENVIRONMENT_ROOMS, {})
        if not isinstance(environment_rooms, dict):
            environment_rooms = {}
        normalized_outdoor = []
        for ent in sorted(selected_outdoor):
            item = reading(self.hass, ent, max_age, outdoor=True)
            if item.metric == "aqi" and item.value is not None:
                aqi = global_aqi(item, environment_global, hass=self.hass)
                item = Reading(item.entity_id, item.name, item.metric, item.value,
                               {"aqi": aqi})
            normalized_outdoor.append(item)
        outdoor_readings = tuple(normalized_outdoor)
        pollen, pollen_sources = global_pollen(self.hass, environment_global, max_age)
        self._tracked.update(pollen_sources)
        extra_outside = ()
        if pollen.get("avoid_ventilation"):
            extra_outside = (Reason("outside_pollen", "Pollen forecast",
                                    f'{pollen["value"]:g} / {pollen["max_scale"]:g}'),)
        warnings = tuple(warning(self.hass, ent, max_age) for ent in config.get(CONF_WARNINGS, []))
        base_plan = evaluate(outdoor_readings, current_weather, warnings, selected_rooms,
                             self.thresholds, extra_outside=extra_outside)
        # Purifier CADR belongs to its own physical controller, not the
        # room. Track native outputs and separately controlled supplies so a
        # reconnect immediately triggers a fresh supervisory evaluation.
        from . import equipment_model as managed_equipment
        from .purifier_capacity import rated_purifiers
        for native_spec in managed_equipment.specs(self):
            self._tracked.update(native_spec.source_entities)
            upstream=managed_equipment.settings(self,native_spec).get("power_switch_entity")
            if isinstance(upstream,str) and upstream:
                self._tracked.add(upstream)
        purifier_ratings={
            monitored.area_id: rated_purifiers(
                self,monitored.area_id,environment_rooms.get(monitored.area_id,{})
            ) for monitored in raw_rooms
        }
        from .device_activation import planning_rooms
        room_climate_configs=planning_rooms(self)
        from .occupancy_policy import (
            AWAY_OVERRIDE_FIELDS, away_override_entities, home_presence,
            room_presence, shared_home_settings,
        )
        # Legacy room trackers also describe household presence. Include
        # every configured room so a known or possible occupant cannot be
        # mislabeled as absent by another room's plan or live command gate.
        shared_presence=self.presence_continuity.context(shared_home_settings(
            config.get(CONF_OCCUPANCY_GLOBAL, {}), room_climate_configs,
        ))
        selected_home_trackers=shared_presence.get("home_trackers")
        environment_trackers=(
            [entity for entity in selected_home_trackers if isinstance(entity,str)]
            if isinstance(selected_home_trackers,list) else []
        )
        # These sources decide whole-home presence even when their legacy
        # room controller is disabled. Arrival must be observed immediately.
        self._tracked.update(environment_trackers)
        for key in AWAY_OVERRIDE_FIELDS:
            self._tracked.update(away_override_entities(shared_presence, key))
        from .arrival_distance import active_trackers
        proximity_sources = active_trackers(shared_presence)
        if proximity_sources:
            self._tracked.update(proximity_sources)
            self._tracked.add("zone.home")
        shared_presence["_room_occupancy_selections"] = {
            area: list(cfg["occupancy_sensors"]) for area, cfg in room_climate_configs.items()
            if isinstance(cfg, dict) and isinstance(cfg.get("occupancy_sensors"), list)
        }
        shared_presence["_room_occupancy_stale_minutes"] = {
            area: cfg["occupancy_stale_minutes"] for area, cfg in room_climate_configs.items()
            if isinstance(cfg, dict) and "occupancy_stale_minutes" in cfg
        }
        shared_presence["_room_occupancy_freshness_mode"] = {
            area: cfg.get("occupancy_freshness_mode", "auto")
            for area, cfg in room_climate_configs.items() if isinstance(cfg, dict)
        }
        home_status, _home_evidence, _home_sources = home_presence(
            self.hass,shared_presence)
        self.arrival_preparation.observe(home_status)
        known_presence_areas = set(room_climate_configs) | {r.area_id for r in raw_rooms}
        observed_rooms = {
            r.area_id: room_presence(
                self.hass, r.area_id, room_climate_configs.get(r.area_id) or {},
                shared_presence, known_areas=known_presence_areas, home_status=home_status,
            ) for r in raw_rooms
        }
        from .device_hierarchy import configured_area_ids
        self.arrival_preparation.rooms.observe(
            shared_presence, known_presence_areas | set(configured_area_ids(config)), observed_rooms)
        environment, changed = build_environment(
            self.hass, raw_rooms, selected_rooms, current_weather, outdoor_readings,
            history=self._environment_history, max_age_minutes=max_age,
            mold_calibrations=config.get(CONF_MOLD_ROOMS, {}),
            room_profiles=environment_rooms,
            source_selections=config.get("room_sources"),
            purifier_ratings_by_room=purifier_ratings,
            outside_safe=base_plan.outdoor_safe,
            home_status=home_status,
            observed_rooms=observed_rooms,
        )
        # Observe selected doors even in rooms without an enabled HVAC
        # controller. Door context is an independent room input, not a window
        # or occupancy source; only the existing authorized climate pipeline
        # may act on the separately verified Eco recommendation.
        from .room_doors import observe as observe_room_door
        for monitored in raw_rooms:
            area_id = monitored.area_id
            cfg = room_climate_configs.get(area_id, {})
            cfg = cfg if isinstance(cfg, dict) else {}
            doors = cfg.get("door_sensors")
            if not (isinstance(doors, list) and doors):
                continue
            current_presence = observed_rooms.get(area_id, ("unknown", "", []))
            measured_temp, _ = room_temperature_evidence(
                self.hass, config, area_id,
                pinned=cfg.get("temperature_entity"), age_minutes=10,
            )
            rh_values = [
                item.value for item in monitored.readings
                if item.metric == "humidity" and item.available is True
                and isinstance(item.value, (int, float))
            ]
            co2_values = [
                item.value for item in monitored.readings
                if item.metric == "co2" and item.available is True
                and isinstance(item.value, (int, float))
            ]
            door = observe_room_door(
                self.hass, area_id, cfg,
                occupancy=current_presence[0],
                occupancy_evidence=current_presence[1],
                home=home_status, temperature_c=measured_temp,
                humidity_rh=sum(rh_values) / len(rh_values) if rh_values else None,
                co2_ppm=max(co2_values) if co2_values else None,
                window_safe=not any(contact.opened is True for contact in monitored.windows),
                sleeping=None,
            )
            # This read-only overview never authorizes an Eco transition.
            # Active climate plans re-evaluate sleep/arrival/safety separately.
            door["eco_active"] = False
            environment.setdefault(area_id, {})["door"] = door
            self._tracked.update(door["sensor_entities"])
        environment["__outside__"] = {"pollen": pollen}
        # Stable metadata refreshes even an empty home's card without storing
        # a ticking countdown in sensor attributes or the plan.
        environment["__arrival_preparation__"] = {
            **self.arrival_preparation.context(home_status),
            "armed": self.arrival_preparation.armed,
            "room_deadlines": {area: request[0] for area, request in
                               self.arrival_preparation.rooms.requests.items()},
            "timeout_minutes": self.arrival_preparation.timeout_minutes,
            "home_status": home_status,
        }
        from .wake_alarm import observe_wake_episodes
        observe_wake_episodes(
            self.hass, self.entry.entry_id, shared_presence, known_presence_areas,
            home_status=home_status, room_settings=room_climate_configs,
            observed_rooms=observed_rooms,
        )
        if (shared_presence.get("wake_alarm_entity") and shared_presence.get("wake_lead_minutes_entity")
                or self._wake_boundary_unsub is not None):
            self._sync_wake_boundary(shared_presence)
        for key in ("occupied_rooms_entity","sleep_rooms_entity","wake_alarm_entity","wake_lead_minutes_entity"):
            entity=shared_presence.get(key)
            if isinstance(entity,str):
                self._tracked.add(entity)
        for key in ("room_occupancy_sensors","home_trackers"):
            for entity in shared_presence.get(key,[]):
                if isinstance(entity,str):
                    self._tracked.add(entity)
        climate_only=()
        if isinstance(room_climate_configs,dict):
            # Climate may be configured in any real HA area; window monitoring
            # remains scoped to CONF_AREAS so notification routes never widen.
            extra_areas=[area for area in room_climate_configs
                         if isinstance(area,str) and area not in monitored_areas]
            climate_only=rooms(
                self.hass,extra_areas,max_age,
                source_selections=config.get("room_sources"),
                excluded_entities=(selected_outdoor |
                                   set(config.get(CONF_EXCLUDED_WINDOWS,[]))),
            ) if extra_areas else ()
            raw_for_climate={r.area_id:r for r in raw_rooms}
            raw_for_climate.update({r.area_id:r for r in climate_only})
            duplicate_devices=duplicate_owners(room_climate_configs)
            # An old installation can contain multiple config entries
            # selecting the same physical actuator. Do not let separate
            # managers issue competing native/switch power commands.
            duplicate_devices.update(
                cross_entry_collisions(
                    self.hass,self.entry.entry_id,room_climate_configs
                )
            )
            for monitored in (*selected_rooms,*climate_only):
                settings=room_climate_configs.get(monitored.area_id,{})
                prior = (
                    self.direct_climate._rooms.get(monitored.area_id).mode
                    if monitored.area_id in self.direct_climate._rooms else
                    self.native_climate.expected_hvac.get(monitored.area_id)
                )
                pmv_air=environment.get(monitored.area_id,{}).get(
                    "international",{}).get("pmv_air_target",{}
                )
                comfort=pmv_air.get("air_temperature_target_c") if (
                    pmv_air.get("status")=="estimate") else None
                temperature_c, temperature_meta = room_temperature_evidence(
                    self.hass, config, monitored.area_id,
                    pinned=settings.get("temperature_entity")
                    if isinstance(settings, dict) else None,
                    age_minutes=10,
                )
                state,tracked=climate_room_plan(
                    self.hass,raw_for_climate[monitored.area_id],settings,
                    selected_temperature_c=temperature_c,
                    temperature_evidence=temperature_meta,
                    selected_humidity_entities=selected_room_sources(
                        config,monitored.area_id,"humidity"),
                    prior_mode=prior,comfort_target_c=comfort,
                    outdoor_safe=base_plan.outdoor_safe,
                    duplicate_equipment=duplicate_devices,
                    # A room without any configured window contact is eligible.
                    # Any discovered/selected contact must still report CLOSED;
                    # missing selected contacts are represented as unknown.
                    require_window_contact=False,
                    global_presence=shared_presence,
                    known_areas=set(room_climate_configs) | set(monitored_areas),
                    arrival_preparation={
                        **self.arrival_preparation.context(home_status, eligible=room_eligible(settings)),
                        "room_preparation_deadline": self.arrival_preparation.rooms.deadline(
                            monitored.area_id, observed_rooms[monitored.area_id][0]
                            if monitored.area_id in observed_rooms else
                            self.arrival_preparation.rooms.occupancy(monitored.area_id)
                        ) if room_eligible(settings) else None,
                    },
                )
                basis=settings.get("target_source","temperature")
                state["target_source"]=basis
                state["comfort_target_evidence"]=(
                    "measured_room_rh_bounded_heuristic"
                    if basis=="auto_comfort" and state.get("automatic_comfort_input_rh") is not None
                    else "fixed_targets_missing_rh"
                    if basis=="auto_comfort"
                    else pmv_air.get("status","not_configured")
                    if basis=="pmv" else "user_configured_temperature_targets"
                )
                # Independent air-quality responses never command hardware.
                # Use physical moisture-ratio evidence, not outdoor RH alone.
                profile=environment_rooms.get(monitored.area_id,{})
                if not isinstance(profile,dict):
                    profile={}
                moist=environment.get(monitored.area_id,{}).get("moisture")
                if not isinstance(moist,dict) or moist.get("status")=="unavailable":
                    station=current_weather[0] if len(current_weather)==1 else None
                    moist=moisture_potential(
                        state.get("temperature_c"),
                        state.get("humidity_management",{}).get("measured_rh"),
                        getattr(station,"temperature_c",None),
                        getattr(station,"humidity",None),
                    )
                state["air_actions"]=air_treatment_plan(
                    raw_for_climate[monitored.area_id].readings,
                    state,state.get("equipment_plan",{}),moist,
                    outside_safe=base_plan.outdoor_safe,
                    science_profile=profile,settings=settings,
                )
                # Fast fan polling may reuse this plan; record when its
                # outdoor-air and sensor evidence was actually evaluated.
                state["air_evidence_at"]=time()
                # An unconfigured optional AQI index must not suppress
                # valid measured particulate/air-pollutant evidence. Missing
                # *physical* pollutant sources still fail the intake gate.
                valid_outside=verified_outdoor_pollution_sources(outdoor_readings)
                state["air_actions"]["outdoor_air_verified"]=(
                    base_plan.outdoor_safe is True and bool(valid_outside)
                    and all(r.value is not None for r in valid_outside)
                )
                substitute=window_substitution(
                    self.hass, raw_for_climate[monitored.area_id],
                    settings, state,
                    {**environment.get(monitored.area_id,{}), "moisture": moist},
                    current_weather, outdoor_readings,
                    outside_safe=base_plan.outdoor_safe,
                    outside_reasons=base_plan.outside_reasons,
                    pending_demands=pending_demands(self,monitored.area_id,state),
                )
                substitute["notify_enabled"]=(
                    settings.get("window_efficiency_notify") is True
                    if isinstance(settings,dict) else False
                )
                alternative_enabled = getattr(
                    getattr(self, "window_open_wait", None),
                    "has_enabled_alternative", None,
                )
                if callable(alternative_enabled):
                    substitute["notify_enabled"] = (
                        substitute["notify_enabled"]
                        or alternative_enabled(monitored.area_id, substitute)
                    )
                state["window_efficiency"]=substitute
                # Previously the DRY/FAN_ONLY advisor existed only in tests:
                # attach its real live plan to the dashboard for heat-pump,
                # AC, and native DRY-only equipment, even without actuation.
                state["native_air_mode_advice"]=native_air_mode_advice(
                    self.hass,monitored.area_id,settings,
                    state.get("equipment_plan",{}),time(),
                )
                if isinstance(settings,dict) and settings.get("enabled"):
                    equipment=state.get("equipment_plan",{})
                    thermal=equipment.get("thermal",{})
                    # Never issue commands for an unowned, shared or competing
                    # appliance. Secondary equipment needs a dedicated driver.
                    if settings.get("controller")=="device":
                        hold=native_plan_hold_reason(
                            settings.get("climate_entity"),equipment,state.get("mode"))
                        if hold is not None:
                            state["status"]="hold"
                            state["reason"]=hold
                    elif equipment.get("status")=="duplicate_equipment_owner":
                        state["status"]="hold"
                        state["reason"]="duplicate_equipment_owner"
                    state["automatic_actuation_enabled"] = (
                        settings.get("allow_actuation") is True and
                        (settings.get("controller") == "device" or
                         settings.get("humidity_setpoint_auto") is True or
                         settings.get("humidity_power_auto") is True or
                         settings.get("fan_speed_auto") is True or
                         settings.get("fan_power_auto") is True or
                         settings.get("dry_fan_mode_auto") is True)
                    )
                    driver = (self.direct_climate if settings.get("controller") in
                              ("on_off","pwm","proportional") else self.native_climate)
                    state["actuation"] = driver.statuses.get(
                        monitored.area_id,{"status":"advisory_only"}
                    )
                    state["humidity_actuation"] = self.native_humidity.statuses.get(
                        monitored.area_id,{"status":"advisory_only"}
                    )
                    state["humidity_power_actuation"] = self.humidity_power.statuses.get(
                        monitored.area_id,{"status":"advisory_only"}
                    )
                    state["secondary_actuation"] = self.secondary_climate.statuses.get(
                        monitored.area_id,{"status":"advisory_only"}
                    )
                    state["fan_actuation"] = self.running_fans.statuses.get(
                        monitored.area_id,{"status":"advisory_only"}
                    )
                    state["fan_power_actuation"] = self.fan_power.statuses.get(
                        monitored.area_id,{"status":"advisory_only"}
                    )
                    state["native_air_mode_actuation"] = self.native_air_mode.statuses.get(
                        monitored.area_id,{"status":"advisory_only"}
                    )
                    # The coordinator must not mistake an arbitrary Door
                    # binary contact for a window. Only persisted room-window
                    # selections can opt a balcony/patio door into this check.
                    state["selected_window_contacts"] = list(
                        selected_room_sources(config, monitored.area_id, "windows") or ()
                    )
                    # All independent device drivers consume ONE per-room
                    # priority/exclusivity decision. They still recheck the
                    # physical state immediately before a device write.
                    state["coordination"]=room_coordination(
                        self.hass,monitored.area_id,settings,state,now=time(),
                    )
                    environment.setdefault(monitored.area_id,{})["climate_plan"]=state
                    self._tracked.update(tracked)
                    self._tracked.update(w.entity_id for w in monitored.windows)
                    self._tracked.update(r.entity_id for r in raw_for_climate[
                        monitored.area_id].readings)
        pid_configs = config.get(CONF_PID_ROOMS, {})
        if not isinstance(pid_configs, dict):
            pid_configs = {}
        pid_statuses = self.pid.configured_statuses(pid_configs)
        for room in selected_rooms:
            if room.area_id in pid_statuses:
                environment.setdefault(room.area_id, {})["climate_pid"] = pid_statuses[room.area_id]
        for pid_config in pid_configs.values():
            if not isinstance(pid_config, dict) or not pid_config.get("enabled"):
                continue
            temperature_entity = pid_config.get("temperature_entity")
            if isinstance(temperature_entity, str):
                self._tracked.add(temperature_entity)
            for entity_id in self.pid._targets(pid_config):
                self._tracked.add(entity_id)
        for profile in environment_rooms.values():
            if not isinstance(profile, dict):
                continue
            for key, entity in profile.items():
                if key.endswith("_entity") and isinstance(entity, str):
                    self._tracked.add(entity)
        for report in environment.values():
            source = report.get("sources", {}).get("indoor_temperature_entity")
            if isinstance(source, str):
                self._tracked.add(source)
        # Never feed any entity generated by this integration back into its
        # own measurement loop, even if an older saved room selection contains
        # that entity ID. Only real external/physical sources may drive plans.
        from .room_sources import native as native_room_source
        self._tracked = {
            entity_id for entity_id in self._tracked
            if native_room_source(self.hass, entity_id)
        }
        # Observe occupancy changes for conditional CO2 decay, but never
        # treat motion activity as reliable evidence of an unoccupied room.
        profiles = config.get(managed_equipment.SETTINGS, {})
        watch_household = bool(shared_presence.get("wake_alarm_entity")
                               and shared_presence.get("wake_lead_minutes_entity")) or (
            isinstance(profiles, dict) and any(
            isinstance(profile, dict) and profile.get("sleep_when_everyone_asleep") is True
            and profile.get("control_mode") in ("automatic", "pid") for profile in profiles.values()))
        if watch_household:
            for selection in shared_presence["_room_occupancy_selections"].values():
                self._tracked.update(s for s in selection if isinstance(s, str) and native_room_source(self.hass, s))
        for state in self.hass.states.async_all("binary_sensor"):
            if (str(state.attributes.get("device_class", "")).casefold() in ("occupancy", "presence")
                    and (watch_household or entity_area(self.hass, state.entity_id) in monitored_areas)
                    and native_room_source(self.hass, state.entity_id)):
                self._tracked.add(state.entity_id)
        if changed:
            self._schedule_environment_save()
        # Solar shading diagnostics share the full read-only dashboard; they
        # never enter Recorder as an unbounded recommendation attribute.
        from .room_sources import selected as selected_room_source
        for area in monitored_areas:
            enrolled = selected_room_source(config, area, "shades") or ()
            if enrolled:
                environment.setdefault(area, {})["shade_cooling"] = (
                    self.shading.statuses.get(area, {
                        "status": "disabled", "selected_covers": list(enrolled)
                    })
                )
                self._tracked.update(enrolled)
                from .shade_cooling import cover_config
                if any(cover_config(config, area, cover)["enabled"]
                       for cover in enrolled):
                    self._tracked.add("sun.sun")
        # One passive, per-entry snapshot for door diagnostics/connectivity.
        # It does not add demands, alter occupancy or dispatch appliances.
        if any(isinstance(room, dict) and room.get("door_sensors")
               for room in room_climate_configs.values()):
            from .door_context import DoorContextMonitor
            monitor = getattr(self, "door_context", None)
            if monitor is None:
                self.door_context = monitor = DoorContextMonitor()
            context_rooms = list({room.area_id: room
                                  for room in (*raw_rooms, *climate_only)}.values())
            _door_reports, door_sources = monitor.update(
                self.hass, config, environment, context_rooms, observed_rooms,
                home_status, outside_safe=(base_plan.outdoor_safe is True
                                          and not base_plan.unavailable_outdoor),
                runtime=getattr(self, "equipment", None),
            )
            self._tracked.update(door_sources)
        elif getattr(self, "door_context", None) is not None:
            self.door_context = None  # No latent history after removing doors.
        air_plan=evaluate(
            outdoor_readings, current_weather, warnings, selected_rooms,
            self.thresholds, environment=environment,
            extra_outside=extra_outside,
        )
        extra=tuple(room for room in climate_only if
                    isinstance(room_climate_configs.get(room.area_id),dict) and
                    room_climate_configs[room.area_id].get("enabled") is True)
        extra_notices=[]
        for room in extra:
            report=environment.get(room.area_id,{}).get("climate_plan",{})
            option=report.get("window_efficiency",{})
            if (option.get("status") != "opportunity" or
                    option.get("notify_enabled") is not True):
                continue
            # Manual, conditional airing may help even in poor weather.
            # Keep the outdoor safety flag intact for mechanical ventilation.
            closed=tuple(w for w in room.windows if w.opened is False)
            if not closed or len(closed)!=len(room.windows):
                continue
            extra_notices.append(Recommendation(
                "open",room.area_id,room.name,closed,(window_reason(option),),
                cautions=window_cautions(option),
            ))
        # Per-room time-based ventilation is NOT an air-quality measurement.
        # Use the same verified room-presence, sleep and physical temperature
        # evidence as the native climate controller, without acquiring any
        # device control. In particular, never infer vacant from no motion.
        from .occupancy_policy import (
            room_presence, home_presence, controlled_sleep_presence,
        )
        from .climate_schedule import scheduled_sleep
        known_areas = {item.area_id for item in (*selected_rooms,*extra)}
        known_areas.update(room_climate_configs)
        shared = shared_presence
        monitored = {room.area_id for room in selected_rooms}
        preferred = list(air_plan.recommendations)
        secondary = list(extra_notices)
        for monitored_room in (*selected_rooms,*extra):
            area_id = monitored_room.area_id
            climate = environment.get(area_id,{}).get("climate_plan",{})
            local_settings = room_climate_configs.get(area_id,{})
            local_settings = local_settings if isinstance(local_settings,dict) else {}
            # Room indicators report current presence. A controller's vacancy
            # delay or comfort assumption must not replace those observations.
            occupied, display_presence_evidence, _sources = (
                observed_rooms.get(area_id) or room_presence(
                    self.hass,area_id,local_settings,shared,
                    known_areas=known_areas,home_status=home_status))
            display_home = home_status
            local_sleep, local_reason = scheduled_sleep(
                local_settings,time(), getattr(self.hass.config,"time_zone",None) or "UTC")
            sleeping, _sleep_reason = controlled_sleep_presence(
                self.hass,area_id,shared,known_areas,home_status=home_status,
                room_status=occupied,local_sleeping=local_sleep,local_reason=local_reason)
            # Expose the same verified evidence to every room header,
            # including air-quality-only rooms with no climate controller.
            # Comfort-policy assumptions must not appear as known presence.
            environment.setdefault(area_id, {})["room_presence"] = {
                "occupancy": occupied,
                "occupancy_evidence": display_presence_evidence,
                "home": display_home,
                "sleeping": sleeping,
                "sleep_evidence": _sleep_reason,
            }
            from .room_sources import room_temperature_evidence
            room_temp, _temperature_sources = room_temperature_evidence(
                self.hass,config,area_id,
                pinned=local_settings.get("temperature_entity"),
                age_minutes=10,
            )
            if room_temp is None and isinstance(climate,dict):
                value = climate.get("temperature_c")
                if isinstance(value,(float,int)) and not isinstance(value,bool):
                    if -60 <= value <= 85:
                        room_temp = float(value)
            temperature_plan = climate if isinstance(climate,dict) else {}
            heat, cool = thermal_targets(self,area_id,temperature_plan)
            status, suggestion = self.ventilation.observe(
                area=area_id,name=monitored_room.name,
                windows=monitored_room.windows,
                occupancy=occupied,sleeping=sleeping,
                has_air_sensor=has_indoor_air_sensor(monitored_room,config,self.hass),
                outside_safe=air_plan.outdoor_safe,
                temperature_c=room_temp,
                heat_target_c=heat,cool_target_c=cool,
            )
            environment.setdefault(area_id,{})["room_ventilation"]=status
            if suggestion is None:
                continue
            current = preferred if area_id in monitored else secondary
            prior = next((rec for rec in current if rec.area_id==area_id),None)
            # An existing OUTDOOR HAZARD close is never suppressed. A
            # verified heat-loss CLOSE overrides an unrelated open suggestion;
            # a time-based OPEN never overrides measured air-quality advice.
            if prior is not None and (prior.action=="close"
                                      or suggestion.action=="open"):
                continue
            if prior is not None:
                current.remove(prior)
            current.append(suggestion)
        self.ventilation.prune(known_areas)
        # Preserve the calculated overall urgency when a new verified window
        # energy-loss close is added in a room with otherwise benign AQ data.
        all_notices=(*preferred,*secondary)
        overall=("close" if any(rec.action=="close" for rec in all_notices)
                 else "open" if any(rec.action=="open" for rec in all_notices)
                 else air_plan.status)
        return replace(
            air_plan,status=overall,
            recommendations=tuple(preferred),
            climate_rooms=extra,
            climate_recommendations=tuple(secondary),
        )

    @callback
    def async_register_lifecycle(self) -> None:
        """Own full HA stop independently from config-entry unload/reload."""
        if self._lifecycle_registered:
            return
        self._lifecycle_registered = True
        self._stop_listener_unsub = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._on_ha_stop,
        )
        self._lifecycle_unsubs.extend((
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._on_ha_started),
        ))

    @callback
    def _on_ha_stop(self, _event: Any = None) -> None:
        if _event is not None:
            # HA removes one-shot listeners before invoking their callback.
            self._stop_listener_unsub = None
        # Revoke scheduling synchronously, before any other stop listener can
        # publish native changes or a previously armed timer can run.
        self.quiesce(shutdown=True)
        self.hass.async_create_task(
            self.async_stop(shutdown=True),
            f"{DOMAIN} bounded shutdown {self.entry.entry_id}",
        )

    @callback
    def _on_ha_started(self, _event: Any = None) -> None:
        if _event is None:
            # A reload may replay this directly after HA is already running.
            for unsubscribe in self._lifecycle_unsubs:
                unsubscribe()
        self._lifecycle_unsubs.clear()
        if not self._active or self._stopping or not is_running(self.hass):
            return
        self.equipment.retry_pending_reviews()
        self.faults.refresh()
        deferred = tuple(self._deferred_announcements)
        self._deferred_announcements.clear()
        self._recalculate()
        for area in deferred:
            if area in self._pending_unsubs or area in self._sending_actions:
                continue
            current = self._active_actions.get(area)
            request = next((rec for rec in
                            (*self.plan.recommendations, *self.plan.climate_recommendations)
                            if rec.area_id == area), None)
            if current is not None and request is not None:
                self._queue_automatic(area, *current, action=request.action)

    async def _async_restore_environment(self) -> None:
        """Load and sanitize presentation history outside the event loop."""
        # Home Assistant Store keeps bounded sensor samples through restart.
        # Pure-logic tests may stub HA without its storage package.
        try:
            from homeassistant.helpers.storage import Store
            self._environment_store = Store(
                self.hass, 1, f"{DOMAIN}.environment_history_{self.entry.entry_id}"
            )
            stored = await self._environment_store.async_load()
            history = await self.hass.async_add_executor_job(EnvironmentHistory.restore, stored)
            if not self._stopping and not is_stopping(self.hass):
                self._environment_history = history
                self._environment_restored = True
        except ImportError:
            _LOGGER.debug("Home Assistant storage not available in test runtime")
        except Exception:
            _LOGGER.exception("Environment history could not be restored; starting empty")

    def _environment_snapshot(self) -> dict:
        """One coalesced save deadline; frequent trend events cannot defer it."""
        self._environment_save_scheduled = False
        return self._environment_history.snapshot()

    def _schedule_environment_save(self) -> None:
        if (self._environment_store is None or not self._environment_restored
                or getattr(self, "_environment_save_scheduled", False)
                or self._stopping or is_stopping(self.hass)):
            return
        self._environment_save_scheduled = True
        self._environment_store.async_delay_save(self._environment_snapshot, 300)

    def _capture_control_trends(self, *, spec: Any = None, **evidence: Any) -> None:
        """Optional presentation evidence must never interrupt physical control."""
        if (not self._active or not self._environment_restored
                or self._stopping or is_stopping(self.hass)):
            return
        try:
            from .control_trend import capture
            if capture(self, spec=spec, **evidence):
                self._schedule_environment_save()
        except Exception:
            # Keep actuator decisions independent of a presentation journal.
            # Avoid repeating a potentially noisy error on every native event.
            if not getattr(self, "_control_trend_error_logged", False):
                self._control_trend_error_logged = True
                _LOGGER.exception("Controller trend observation could not be recorded")

    async def async_start(self) -> None:
        """Restore independent stores with bounded parallelism before control."""
        self.async_register_lifecycle()
        if self._stopping or is_stopping(self.hass):
            raise asyncio.CancelledError("Home Assistant is stopping")
        from .wake_alarm import async_start_wake
        operations = (
            ("environment history", self._async_restore_environment),
            ("presence", self.presence_continuity.async_start),
            ("arrival preparation", self.arrival_preparation.async_start),
            *((( "fault notices", self.faults.async_restore),)
              if callable(getattr(self.faults, "async_restore", None)) else ()),
            ("wake alarm", lambda: async_start_wake(
                self.hass, self.entry.entry_id,
                self.settings.get(CONF_OCCUPANCY_GLOBAL, {}))),
            *((name, controller.async_start) for name, controller in self._controllers()
              if name not in {"fault_monitor", "presence_continuity", "arrival_preparation"}),
        )
        semaphore = asyncio.Semaphore(STARTUP_LOAD_CONCURRENCY)
        restore_tasks = {}

        async def restore(name, operation):
            # Arrival observes household occupancy as it restores its deadline.
            # Preserve persisted absence continuity before that observation;
            # other stores remain independent and may restore concurrently.
            if name == "arrival preparation":
                await restore_tasks["presence"]
            async with semaphore:
                if self._stopping or is_stopping(self.hass):
                    raise asyncio.CancelledError("Home Assistant is stopping")
                await operation()
                if self._stopping or is_stopping(self.hass):
                    raise asyncio.CancelledError("Home Assistant stopped during restoration")

        for name, operation in operations:
            restore_tasks[name] = asyncio.create_task(
                restore(name, operation), name=f"HEM restore {name}",
            )
        tasks = set(restore_tasks.values())
        self._startup_tasks.update(tasks)
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            # Setup cancellation cannot allow an unfinished restore to later
            # reactivate this manager. The bounded stop path also owns these.
            await asyncio.wait(tasks, timeout=STOP_CANCEL_GRACE_SECONDS)
            raise
        finally:
            self._startup_tasks.difference_update(task for task in tasks if task.done())
        if self._stopping or is_stopping(self.hass):
            raise asyncio.CancelledError("Home Assistant stopped during setup")
        self._active = True
        self._unsubs.extend((
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._on_state_changed),
            self.hass.bus.async_listen("entity_registry_updated", self._on_registry_changed),
            self.hass.bus.async_listen("device_registry_updated", self._on_registry_changed),
            self.hass.bus.async_listen("area_registry_updated", self._on_registry_changed),
            async_track_time_interval(self.hass, self._on_interval, timedelta(minutes=5),
                                      cancel_on_shutdown=True),
            async_track_time_interval(self.hass, self._on_fast_climate_interval, timedelta(seconds=30),
                                      cancel_on_shutdown=True),
        ))
        # Establish current native error states as a baseline. These are
        # visible immediately, but are not falsely announced as new faults
        # after every Home Assistant restart.
        self.faults.start()
        self._recalculate(initial=True)
        # Integration reload after HA has already started has no future
        # STARTED event. Replay optional notices only after restoration ends.
        if is_running(self.hass):
            self._on_ha_started()

    @callback
    def _shade_updated(self) -> None:
        """Report per-room shade decisions without listening to our own entities."""
        if self._active:
            self._recalculate()

    @callback
    def _pid_updated(self) -> None:
        """Update existing single sensor dashboard without creating PID entities."""
        if not self._active:
            return
        saved = self.settings.get(CONF_PID_ROOMS, {})
        if not isinstance(saved, dict):
            return
        environment = {key: dict(val) for key, val in self.plan.environment.items()}
        for area, status in self.pid.configured_statuses(saved).items():
            environment.setdefault(area, {})["climate_pid"] = status
        self.plan = replace(self.plan, environment=environment)
        async_dispatcher_send(self.hass, f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

    def climate_diagnostics(self, area:str|None=None) -> dict[str,Any]:
        """Read-only commissioning evidence for the explicitly configured rooms."""
        configured=self.settings.get(CONF_CLIMATE_ROOMS,{})
        plans={key:value.get("climate_plan",{})
               for key,value in self.plan.environment.items()
               if isinstance(value,dict)}
        return climate_commissioning_report(
            self.hass,configured,plans,area=area,
            entry_id=self.entry.entry_id,
        )

    async def async_climate_control(self, area:str, action:str) -> dict[str, Any]:
        if not self._active or self._stopping or not is_running(self.hass):
            return {"accepted": False, "reason": "home_assistant_not_running"}
        configured=self.settings.get(CONF_CLIMATE_ROOMS,{})
        if not isinstance(configured,dict) or not isinstance(configured.get(area),dict):
            return {"accepted":False,"reason":"room_not_configured"}
        profile=configured[area]
        if profile.get("enabled") is not True or profile.get("allow_actuation") is not True:
            return {"accepted":False,"reason":"climate_control_not_enabled"}
        if profile.get("controller") in ("on_off","pwm","proportional"):
            primary=await self.direct_climate.command(area,action,configured)
        elif profile.get("controller")=="environment":
            primary={"accepted":True,"reason":"environment_only_no_primary_hvac"}
        elif profile.get("controller")=="device" and profile.get("mode")=="dry":
            primary={"accepted":True,"reason":"dry_only_no_temperature_controller"}
        else:
            primary=await self.native_climate.command(area,action)
        results={"primary":primary}
        if profile.get("humidity_setpoint_auto") is True:
            results["humidity_setpoint"]=await self.native_humidity.command(area,action)
        if profile.get("humidity_power_auto") is True:
            results["humidity_power"]=await self.humidity_power.command(area,action)
        if profile.get("secondary_climate_setpoint_auto") is True:
            results["secondary_climate"]=await self.secondary_climate.command(area,action)
        if profile.get("fan_speed_auto") is True:
            results["fan_speed"]=await self.running_fans.command(area,action)
        if profile.get("fan_power_auto") is True:
            results["fan_power"]=await self.fan_power.command(area,action)
        if profile.get("dry_fan_mode_auto") is True:
            results["native_air_mode"]=await self.native_air_mode.command(area,action)
        if len(results)==1:
            return primary
        return {**primary,**results,
                "accepted":all(r.get("accepted") is True for r in results.values())}

    @callback
    def _air_mode_updated(self) -> None:
        if not self._active:
            return
        environment={key:dict(value) for key,value in self.plan.environment.items()}
        for area,status in self.native_air_mode.statuses.items():
            if area in environment and "climate_plan" in environment[area]:
                plan={**environment[area]["climate_plan"],
                      "native_air_mode_actuation":status}
                environment[area]["climate_plan"]=plan
        self.plan=replace(self.plan,environment=environment)
        async_dispatcher_send(self.hass,f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

    @callback
    def _fan_power_updated(self) -> None:
        if not self._active:
            return
        environment={key:dict(value) for key,value in self.plan.environment.items()}
        for area,status in self.fan_power.statuses.items():
            if area in environment and "climate_plan" in environment[area]:
                plan={**environment[area]["climate_plan"],
                      "fan_power_actuation":status}
                environment[area]["climate_plan"]=plan
        self.plan=replace(self.plan,environment=environment)
        async_dispatcher_send(self.hass,f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

    @callback
    def _fan_updated(self) -> None:
        if not self._active:
            return
        environment={key:dict(value) for key,value in self.plan.environment.items()}
        for area,status in self.running_fans.statuses.items():
            if area in environment and "climate_plan" in environment[area]:
                plan={**environment[area]["climate_plan"],
                      "fan_actuation":status}
                environment[area]["climate_plan"]=plan
        self.plan=replace(self.plan,environment=environment)
        async_dispatcher_send(self.hass,f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

    @callback
    def _secondary_updated(self) -> None:
        if not self._active:
            return
        environment={key:dict(value) for key,value in self.plan.environment.items()}
        for area,status in self.secondary_climate.statuses.items():
            if area in environment and "climate_plan" in environment[area]:
                plan={**environment[area]["climate_plan"],
                      "secondary_actuation":status}
                environment[area]["climate_plan"]=plan
        self.plan=replace(self.plan,environment=environment)
        async_dispatcher_send(self.hass,f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

    @callback
    def _humidity_power_updated(self) -> None:
        if not self._active:
            return
        environment={key:dict(value) for key,value in self.plan.environment.items()}
        for area,status in self.humidity_power.statuses.items():
            if area in environment and "climate_plan" in environment[area]:
                plan={**environment[area]["climate_plan"],
                      "humidity_power_actuation":status}
                environment[area]["climate_plan"]=plan
        self.plan=replace(self.plan,environment=environment)
        async_dispatcher_send(self.hass,f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

    @callback
    def _humidity_updated(self) -> None:
        if not self._active:
            return
        environment={key:dict(value) for key,value in self.plan.environment.items()}
        for area,status in self.native_humidity.statuses.items():
            if area in environment and "climate_plan" in environment[area]:
                plan={**environment[area]["climate_plan"],
                      "humidity_actuation":status}
                environment[area]["climate_plan"]=plan
        self.plan=replace(self.plan,environment=environment)
        async_dispatcher_send(self.hass,f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

    @callback
    def _direct_climate_updated(self) -> None:
        if not self._active:
            return
        environment={key:dict(val) for key,val in self.plan.environment.items()}
        for area,status in self.direct_climate.statuses.items():
            if area in environment and "climate_plan" in environment[area]:
                plan={**environment[area]["climate_plan"],"actuation":status}
                environment[area]["climate_plan"]=plan
        self.plan=replace(self.plan,environment=environment)
        async_dispatcher_send(self.hass,f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

    async def async_pid_control(self, area: str, action: str) -> dict[str, Any]:
        if not self._active or self._stopping or not is_running(self.hass):
            return {"accepted": False, "reason": "home_assistant_not_running"}
        configs = self.settings.get(CONF_PID_ROOMS, {})
        return await self.pid.async_action(area, action, configs)

    @callback
    def _on_registry_changed(self, event: Event) -> None:
        if not self._active or self._stopping or is_stopping(self.hass):
            return
        # HA registers our own Room Environment and controller entities
        # during setup. Those registry writes must not re-trigger all room
        # calculations and resend every entity over the dispatcher.
        entity_id = event.data.get("entity_id")
        if isinstance(entity_id, str):
            from homeassistant.helpers import entity_registry as er
            record = er.async_get(self.hass).async_get(entity_id)
            if record is not None and getattr(record, "platform", None) == DOMAIN:
                from .arrival_preparation import ENTITY_SUFFIXES
                if getattr(record, "unique_id", None) in {
                    f"{self.entry.entry_id}_{suffix}"
                    for _platform, suffix in ENTITY_SUFFIXES.values()
                }:
                    # The card follows registry IDs, including user renames.
                    # Refresh presentation only; registration is not new
                    # physical evidence and must not restart device loops.
                    async_dispatcher_send(
                        self.hass, f"{SIGNAL_UPDATED}_{self.entry.entry_id}",
                    )
                return
        device_id = event.data.get("device_id")
        if isinstance(device_id, str):
            hierarchy = getattr(self, "_device_hierarchy", {})
            if device_id in {
                hierarchy.get("home_device_id"),
                *hierarchy.get("areas", {}).values(),
                *(item.get("device_id") for item in
                  hierarchy.get("controllers", {}).values()),
            }:
                return
        from .removed_sources import capture_removal
        capture_removal(self, event)
        # Native registry membership may change when a manufacturer
        # integration adds its own diagnostic/error entity after startup.
        if self._registry_refresh_handle is None:
            self._registry_refresh_handle = self.hass.loop.call_later(
                REGISTRY_REFRESH_SECONDS, self._flush_registry_refresh,
            )

    @callback
    def _flush_registry_refresh(self) -> None:
        self._registry_refresh_handle = None
        if not self._active or self._stopping or is_stopping(self.hass):
            return
        from .removed_sources import pending_removal
        if pending_removal(self):
            # Normal unload drains all Store writers before cleanup touches
            # their journals. Do not edit them from a registry callback.
            reconcile = getattr(self.faults, "reconcile_queued_notices", None)
            if callable(reconcile):
                reconcile()
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
            return
        self.faults.refresh()
        self._queue_source_refresh()

    @callback
    def _queue_source_refresh(self) -> None:
        """Coalesce startup event bursts without delaying live control events.

        Before CoreState.running the equipment controller is fail-closed, but
        hundreds of native and registry sources can appear in separate loop
        turns. Coalesce their *dashboard* rebuilds for at most 750 ms.
        Native availability and fault observers run immediately beforehand.
        Once HA is running, a tracked source change is always queued for the
        next loop turn, including when a startup rebuild is still pending.
        """
        if not self._active or getattr(self, "_stopping", False) or is_stopping(self.hass):
            return
        state = getattr(getattr(self.hass, "state", None), "value",
                        getattr(self.hass, "state", None))
        starting = isinstance(state, str) and state.lower() in {"starting", "not_running"}
        if self._source_refresh_handle is not None:
            if starting or not self._startup_refresh_pending:
                return
            # HA became RUNNING: do not inherit startup's shorter deadline
            # for newly live safety evidence.
            self._source_refresh_handle.cancel()
            self._source_refresh_handle = None
        self._startup_refresh_pending = starting
        if starting:
            self._source_refresh_handle = self.hass.loop.call_later(
                0.75, self._flush_source_refresh,
            )
        else:
            self._source_refresh_handle = self.hass.loop.call_soon(
                self._flush_source_refresh,
            )

    @callback
    def _flush_source_refresh(self) -> None:
        self._source_refresh_handle = None
        self._startup_refresh_pending = False
        if self._active and not getattr(self, "_stopping", False) and not is_stopping(self.hass):
            self._recalculate()

    @callback
    def _sync_wake_boundary(self, settings: dict) -> None:
        """One timer per entry; source changes can move or cancel the deadline."""
        from .wake_alarm import alarm_evidence
        stamp = time()
        deadline = alarm_evidence(self.hass, settings, now=stamp).get("wake_at")
        deadline = deadline if deadline is not None and deadline > stamp else None
        if self._wake_boundary == deadline:
            return
        if self._wake_boundary_unsub is not None:
            self._wake_boundary_unsub()
        self._wake_boundary, self._wake_boundary_unsub = deadline, None
        if deadline is not None:
            @callback
            def due(_now):
                if self._active and self._wake_boundary == deadline:
                    self._wake_boundary, self._wake_boundary_unsub = None, None
                    self._recalculate()
            self._wake_boundary_unsub = async_call_later(self.hass, deadline - stamp, due)

    @callback
    def _on_interval(self, _now: Any) -> None:
        self._recalculate()
        reconcile = getattr(getattr(self, "faults", None), "reconcile_queued_notices", None)
        if callable(reconcile):
            reconcile()

    @callback
    def _on_fast_climate_interval(self, _now: Any) -> None:
        # PWM edges require faster scheduling than the 5-minute air-quality
        # refresh. Use the last validated plan; _tick rechecks sensor freshness.
        if not self._active or getattr(self, "_stopping", False) or is_stopping(self.hass):
            return
        door_monitor = getattr(self, "door_context", None)
        if door_monitor is not None and door_monitor.should_refresh(time()):
            self._recalculate()
            return
        # Sun elevation and stable weather release timers need clock ticks
        # even when no physical climate equipment is selected in this room.
        from .shade_cooling import cover_config
        from .room_sources import selected as selected_room
        shade_clock = any(cover_config(self.settings, area, cover)["enabled"]
                          for area in self.settings.get(CONF_AREAS, [])
                          for cover in (selected_room(self.settings, area, "shades") or ()))
        if claimed_sources(self):
            # Per-device control requires fresh occupancy/outdoor plans at every
            # 30-second decision boundary, independently of notification timing.
            self._recalculate()
            return
        if shade_clock:
            # Shade-only homes need the current solar clock every 30 seconds,
            # not a full indoor-environment rebuild. The shade controller
            # evaluates current sun, weather, window and temperature evidence
            # itself and still enforces its durable movement safety.
            # Preserve existing full refresh for combined legacy controllers.
            active_legacy, _ = equipment_legacy_settings(self)
            if isinstance(active_legacy, dict) and active_legacy:
                self._recalculate()
            else:
                self.shading.schedule()
            return
        settings, _ = equipment_legacy_settings(self)
        if not isinstance(settings,dict) or not settings:
            return
        plans={area:item.get("climate_plan",{})
               for area,item in self.plan.environment.items()
               if isinstance(item,dict) and "climate_plan" in item}
        # Fan power/speed checks use a strict 120-second outdoor-air evidence
        # lifetime. Refresh the *whole* scientific/environmental plan before
        # it expires, not only every five minutes. This recalculation also
        # recomputes unified arbitration and dispatches all controllers once.
        now=time()
        active_air_rooms=[
            area for area,conf in settings.items()
            if isinstance(conf,dict) and conf.get("enabled") is True
            and (conf.get("fan_speed_auto") is True or
                 conf.get("fan_power_auto") is True)
        ]
        if active_air_rooms and any(
            isinstance(plans.get(area),dict) and bool(plans[area])
            and (
                not isinstance(plans[area].get("air_evidence_at"),(int,float))
                or not 0 <= now-plans[area]["air_evidence_at"] < 90
            )
            for area in active_air_rooms
        ):
            self._recalculate()
            return
        pid_settings=self.settings.get(CONF_PID_ROOMS,{})
        self.direct_climate.schedule(settings,plans,pid_rooms=pid_settings,native_rooms=settings)
        self.native_humidity.schedule(settings,plans)
        self.humidity_power.schedule(settings,plans)
        self.secondary_climate.schedule(settings,plans,pid_rooms=pid_settings)
        self.running_fans.schedule(settings,plans)
        self.fan_power.schedule(settings,plans)
        self.native_air_mode.schedule(settings,plans)

    @callback
    def _on_state_changed(self, event: Event) -> None:
        if not self._active or getattr(self, "_stopping", False) or is_stopping(self.hass):
            return
        entity_id = event.data.get("entity_id")
        # Fault monitoring has its own exact device-registry source index,
        # independent of the environmental measurement selections.
        fault_monitor = getattr(self, "faults", None)
        if fault_monitor is not None:
            fault_monitor.state_changed(entity_id)
        if entity_id not in self._tracked:
            return
        from .room_sources import native as native_room_source
        if not native_room_source(self.hass, entity_id):
            return  # Never use our own climate/overview as measurement input.
        old, new = event.data.get("old_state"), event.data.get("new_state")
        close_cooldown = getattr(self, "window_close_cooldown", None)
        if close_cooldown is not None:
            close_cooldown.state_changed(entity_id, old, new)
        door_monitor = getattr(self, "door_context", None)
        if door_monitor is not None:
            door_monitor.state_changed(entity_id, old, new, time())
        # Native availability changes must reach the physical controller
        # before the room-plan refresh, so its 30s restart-settle clock starts
        # at the actual HA reconnect event rather than on a later poll.
        equipment = getattr(self, "equipment", None)
        if equipment is not None:
            equipment.observe_native_availability(entity_id, old, new)
        if (old is not None and new is not None and
                old.state == new.state and old.attributes == new.attributes):
            return  # A repeated report has not changed the source evidence.
        preparation = getattr(self, "arrival_preparation", None)
        if preparation is not None:
            preparation.observe_current()
        self._queue_source_refresh()

    def _automatic_channels_enabled(self) -> bool:
        """Automatic announcements are independent from AI/Hub selection."""
        settings = self.settings
        return bool(settings.get(CONF_AUTO_NOTIFY) or settings.get(CONF_AUTO_TTS))

    @property
    def repeat_minutes(self) -> int:
        """Missing options from older installs inherit ten minutes."""
        raw = self.settings.get(CONF_REPEAT_MINUTES, DEFAULT_REPEAT_MINUTES)
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_REPEAT_MINUTES
        return value if 0 <= value <= MAX_REPEAT_MINUTES else DEFAULT_REPEAT_MINUTES

    @staticmethod
    def _plan_without_poll_clock(plan: Plan) -> Plan:
        """Ignore internal evidence timestamps in outward entity change checks.

        `air_evidence_at` is refreshed on every _capture() and is needed for
        fan/air safety freshness, but it is *not* a change of any HA sensor or
        controlled device. Comparing raw plans made every polling/registry
        event broadcast every manager entity, and could feed back into itself.
        """
        environment = {}
        for area_id, payload in plan.environment.items():
            if not isinstance(payload, dict):
                environment[area_id] = payload
                continue
            climate = payload.get("climate_plan")
            if isinstance(climate, dict) and "air_evidence_at" in climate:
                environment[area_id] = {
                    **payload,
                    "climate_plan": {
                        key: value for key, value in climate.items()
                        if key != "air_evidence_at"
                    },
                }
            else:
                environment[area_id] = payload
        return replace(plan, environment=environment)

    @callback
    def _recalculate(self, *, initial: bool = False) -> None:
        if self._source_refresh_handle is not None:
            self._source_refresh_handle.cancel()
            self._source_refresh_handle = None
        self._startup_refresh_pending = False
        if not self._active or getattr(self, "_stopping", False) or is_stopping(self.hass):
            return
        new_plan = self.window_open_wait.prepare(self._capture())
        close_cooldown = getattr(self, "window_close_cooldown", None)
        if close_cooldown is not None:
            new_plan = close_cooldown.prepare(new_plan)
        previous_plan = self.plan
        # Always keep the newest evidence and schedule the physical drivers;
        # only publish state when sensor observations or decisions changed.
        visible_changed = (
            self._plan_without_poll_clock(new_plan)
            != self._plan_without_poll_clock(previous_plan)
        )
        self.plan = new_plan
        self._capture_control_trends()
        if visible_changed:
            async_dispatcher_send(self.hass, f"{SIGNAL_UPDATED}_{self.entry.entry_id}")

        native_configs, configured_pid = equipment_legacy_settings(self)
        self.pid.schedule(new_plan.rooms, configured_pid, initial=initial)
        plans={area:data.get("climate_plan",{})
               for area,data in new_plan.environment.items()
               if isinstance(data,dict)}
        self.native_climate.schedule(
            native_configs, plans, pid_rooms=configured_pid,
        )
        self.direct_climate.schedule(
            native_configs, plans, pid_rooms=configured_pid,
            native_rooms=native_configs,
        )
        self.native_humidity.schedule(native_configs, plans)
        self.humidity_power.schedule(native_configs, plans)
        self.secondary_climate.schedule(native_configs, plans,
                                        pid_rooms=configured_pid)
        self.running_fans.schedule(native_configs,plans)
        self.fan_power.schedule(native_configs,plans)
        self.native_air_mode.schedule(native_configs,plans)
        self.equipment.schedule()
        self.shading.schedule()
        self.away_windows.observe(initial=initial)

        previous = self._active_actions
        notices=(*new_plan.recommendations,*new_plan.climate_recommendations)
        current = {
            rec.area_id: (rec.action_signature, rec.reason_signature)
            for rec in notices
        }
        for area_id in previous.keys() - current.keys():
            self._cancel_pending(area_id)
            self._cancel_repeat(area_id)
        # Install the current keys before arming timers, so callbacks always
        # recheck the latest action and cause.
        self._active_actions = current
        for rec in notices:
            area_id = rec.area_id
            new_keys = current[area_id]
            old_keys = previous.get(area_id)
            if old_keys is None or old_keys[0] != new_keys[0]:
                self._cancel_pending(area_id)
                self._cancel_repeat(area_id)
                # Startup still needs its first actionable request when the
                # user has disabled repeat reminders. Ordinary opening advice
                # keeps its stability delay; a bounded pre-start opportunity
                # must be requested before the relevant device can start.
                self._queue_automatic(area_id, *new_keys, action=rec.action)
            elif old_keys[1] != new_keys[1]:
                # A changed cause or outside caution gets its own stable
                # first announcement even when repeat reminders are disabled.
                self._cancel_repeat(area_id)
                self._cancel_pending(area_id)
                self._queue_automatic(area_id, *new_keys, action=rec.action)
            elif (getattr(rec,"wait_seconds",0) > 0
                  and new_plan.environment.get(area_id,{}).get(
                      "window_open_wait",{}).get("status") == "window_request_pending"
                  and area_id not in self._pending_unsubs
                  and area_id not in self._sending_actions):
                # An existing indoor-air request can acquire a relevant idle
                # device later. Submit this newly bounded start opportunity
                # even though the underlying pollutant reason is unchanged.
                self._cancel_repeat(area_id)
                self._queue_automatic(area_id,*new_keys,action=rec.action)

    @callback
    def _queue_automatic(
        self, area_id: str, action_key: str, reason_key: str, *, action: str
    ) -> None:
        if not self._active or getattr(self, "_stopping", False) or is_stopping(self.hass):
            return
        if not self._automatic_channels_enabled():
            return
        if not is_running(self.hass):
            self._deferred_announcements.add(area_id)
            return
        self._deferred_announcements.discard(area_id)
        request = next((rec for rec in
                        (*self.plan.recommendations,*self.plan.climate_recommendations)
                        if rec.area_id == area_id
                        and rec.action_signature == action_key
                        and rec.reason_signature == reason_key), None)
        should_announce = getattr(getattr(self, "window_open_wait", None),
                                  "should_announce", None)
        if request is not None and callable(should_announce) and not should_announce(request):
            return
        delay = (0 if action == "close" or getattr(request,"wait_seconds",0) > 0
                 else ANNOUNCE_OPEN_STABLE_SECONDS)
        self._pending_unsubs[area_id] = async_call_later(
            self.hass, delay,
            callback(lambda _now: self._execute_automatic(area_id, action_key, reason_key)),
        )

    @callback
    def _schedule_repeat(
        self, area_id: str, action_key: str, reason_key: str
    ) -> None:
        minutes = self.repeat_minutes
        if (
            minutes == 0 or not self._active or not is_running(self.hass)
            or getattr(self, "_stopping", False)
            or not self._automatic_channels_enabled()
            or self._active_actions.get(area_id) != (action_key, reason_key)
            or area_id in self._repeat_unsubs
        ):
            return
        request = next((rec for rec in
                        (*self.plan.recommendations,*self.plan.climate_recommendations)
                        if rec.area_id == area_id
                        and rec.action_signature == action_key
                        and rec.reason_signature == reason_key), None)
        should_announce = getattr(getattr(self, "window_open_wait", None),
                                  "should_announce", None)
        if request is not None and callable(should_announce) and not should_announce(request):
            return
        self._repeat_unsubs[area_id] = async_call_later(
            self.hass, minutes * 60,
            callback(lambda _now: self._execute_automatic(
                area_id, action_key, reason_key, repeat=True
            )),
        )

    @callback
    def _execute_automatic(
        self, area_id: str, action_key: str, reason_key: str,
        *, repeat: bool = False,
    ) -> None:
        """Re-evaluate at the deadline before announcing a persistent cause."""
        (self._repeat_unsubs if repeat else self._pending_unsubs).pop(area_id, None)
        if not self._active or getattr(self, "_stopping", False) or is_stopping(self.hass):
            return
        if not is_running(self.hass):
            self._deferred_announcements.add(area_id)
            return
        self._recalculate()
        if (
            self._active_actions.get(area_id) != (action_key, reason_key)
            or not self._automatic_channels_enabled()
        ):
            return
        rec = next(
            (rec for rec in
             (*self.plan.recommendations,*self.plan.climate_recommendations)
             if rec.area_id == area_id),
            None,
        )
        if rec is None:
            return
        should_announce = getattr(getattr(self, "window_open_wait", None),
                                  "should_announce", None)
        if callable(should_announce) and not should_announce(rec):
            return
        if area_id in self._sending_actions:
            return
        if (
            not repeat and rec.action == "open"
            and not getattr(rec,"wait_seconds",0)
            and monotonic() - self._last_sent.get(action_key, float("-inf"))
            < ANNOUNCE_COOLDOWN_SECONDS
        ):
            # Keep the existing anti-flapping cooldown for *new* open events.
            # Timed reminders deliberately bypass it (10 < 15 minutes).
            self._schedule_repeat(area_id, action_key, reason_key)
            return
        self._sending_actions[area_id] = (action_key,reason_key)
        task = create_background_task(
            self.hass, self.entry, self._send_automatic(area_id, action_key, reason_key),
            f"{DOMAIN} room announcement {self.entry.entry_id} {area_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send_automatic(
        self, area_id: str, action_key: str, reason_key: str
    ) -> None:
        """Serialize each room's reminder relative to completed submission."""
        try:
            if self._active_actions.get(area_id) != (action_key, reason_key):
                return
            result = await self.async_announce(channels="auto", areas=[area_id])
            if result.get("submitted", 0):
                self._last_sent[action_key] = monotonic()
                # A room-entry / wake ventilation nudge is once per event,
                # never repeated every ten minutes after acceptance by Hub.
                rec = next((
                    notice for notice in
                    (*self.plan.recommendations,*self.plan.climate_recommendations)
                    if notice.area_id == area_id
                    and notice.action_signature == action_key
                    and notice.reason_signature == reason_key
                ),None)
                if (rec is not None and rec.reasons
                        and rec.reasons[0].code in (
                            "air_refresh_wake","air_refresh_return"
                        )):
                    self.ventilation.acknowledge(
                        area_id,rec.reasons[0].code)
                    self._recalculate()
        except asyncio.CancelledError:
            raise
        except Exception:
            waiter = getattr(self,"window_open_wait",None)
            if waiter is not None:
                rec = next((item for item in
                            (*self.plan.recommendations,*self.plan.climate_recommendations)
                            if item.area_id == area_id
                            and item.action_signature == action_key
                            and item.reason_signature == reason_key),None)
                if rec is not None:
                    waiter.submission_failed(rec)
            _LOGGER.exception("Air quality announcement failed for room %s", area_id)
        finally:
            self._sending_actions.pop(area_id,None)
            current = self._active_actions.get(area_id)
            current_request = next((item for item in
                                    (*self.plan.recommendations,*self.plan.climate_recommendations)
                                    if item.area_id == area_id),None)
            pending_device = bool(
                current_request is not None
                and getattr(current_request, "wait_devices", ())
                and self.plan.environment.get(area_id, {}).get(
                    "window_open_wait", {}).get("status") == "window_request_pending"
            )
            if (self._active and current is not None
                    and (current != (action_key,reason_key) or pending_device)):
                # A sensor/caution change during a slow handoff must not lose
                # its new notice or create overlapping room submissions. The
                # same measured cause can also gain another waiting device;
                # its request was not part of the completed handoff's ACK.
                rec = current_request
                if rec is not None:
                    self._cancel_repeat(area_id)
                    self._cancel_pending(area_id)
                    self._queue_automatic(area_id,*current,action=rec.action)
            else:
                self._schedule_repeat(area_id,action_key,reason_key)

    @callback
    def _cancel_pending(self, area_id: str | None = None) -> None:
        selected = (
            list(self._pending_unsubs)
            if area_id is None else [area_id]
        )
        for key in selected:
            unsubscribe = self._pending_unsubs.pop(key, None)
            if unsubscribe is not None:
                try:
                    unsubscribe()
                except Exception:
                    _LOGGER.exception("Could not cancel pending announcement for %s",key)

    @callback
    def _cancel_repeat(self, area_id: str | None = None) -> None:
        selected = (
            list(self._repeat_unsubs)
            if area_id is None else [area_id]
        )
        for key in selected:
            unsubscribe = self._repeat_unsubs.pop(key, None)
            if unsubscribe is not None:
                try:
                    unsubscribe()
                except Exception:
                    _LOGGER.exception("Could not cancel repeating announcement for %s",key)

    def _controllers(self) -> tuple:
        return (
            ("fault_monitor",self.faults),
            ("equipment",self.equipment),
            ("shading",self.shading),
            ("presence_continuity",self.presence_continuity),
            ("arrival_preparation",self.arrival_preparation),
            *((("window_close_cooldown", self.window_close_cooldown),)
              if getattr(self, "window_close_cooldown", None) is not None else ()),
            ("pid",self.pid),("native_climate",self.native_climate),
            ("direct_climate",self.direct_climate),
            ("native_humidity",self.native_humidity),
            ("humidity_power",self.humidity_power),
            ("secondary_climate",self.secondary_climate),
            ("running_fans",self.running_fans),
            ("fan_power",self.fan_power),
            ("native_air_mode",self.native_air_mode),
        )

    @callback
    def quiesce(self, *, shutdown: bool = False) -> None:
        """Revoke scheduling immediately; retain journals and tasks for draining."""
        self._active = False
        self._stopping = True
        self._shutdown_requested = self._shutdown_requested or shutdown

        def release(name, operation):
            try:
                operation()
            except Exception:
                self._quiesce_failed = True
                _LOGGER.exception("Could not stop HEM %s", name)

        if self._wake_boundary_unsub is not None:
            release("wake boundary", self._wake_boundary_unsub)
        self._wake_boundary, self._wake_boundary_unsub = None, None
        for attribute in ("_source_refresh_handle", "_registry_refresh_handle"):
            handle = getattr(self, attribute, None)
            if handle is not None:
                release(attribute, handle.cancel)
            setattr(self, attribute, None)
        self._startup_refresh_pending = False
        self._cancel_pending()
        self._cancel_repeat()
        self._deferred_announcements.clear()
        self._active_actions.clear()
        for unsubscribe in (*self._unsubs, *self._lifecycle_unsubs):
            release("listener", unsubscribe)
        self._unsubs.clear()
        self._lifecycle_unsubs.clear()
        # During an ordinary reload, keep the STOP listener until cleanup
        # finishes so a concurrent full-HA stop can revoke reload safe-OFF work.
        if self._shutdown_requested and self._stop_listener_unsub is not None:
            release("stop listener", self._stop_listener_unsub)
            self._stop_listener_unsub = None
        release("away window alerts", self.away_windows.stop)
        release("ventilation monitor", self.ventilation.clear)
        release("window requests", self.window_open_wait.stop)
        from .wake_alarm import quiesce_wake
        release("wake alarm", lambda: quiesce_wake(
            self.hass, self.entry.entry_id, shutdown=self._shutdown_requested,
        ))
        for name, controller in self._controllers():
            try:
                controller.quiesce(shutdown=self._shutdown_requested)
            except Exception:
                # Continue revoking every other controller on a partial failure.
                self._quiesce_failed = True
                _LOGGER.exception("Could not quiesce HEM controller %s", name)
        for task in (*self._tasks, *self._startup_tasks):
            if not task.done() and not task.cancelling():
                task.cancel()

    async def async_stop(self, *, shutdown: bool = False) -> bool:
        """Share one bounded cleanup; failed teardown cannot permit replacement."""
        self.quiesce(shutdown=shutdown)
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(
                self._async_finish_stop(), name=f"HEM teardown {self.entry.entry_id}",
            )
        return await asyncio.shield(self._stop_task)

    async def _async_finish_stop(self) -> bool:
        from .wake_alarm import async_stop_wake

        async def flush_environment():
            # A STOP during the initial load must never replace unread history
            # with this manager's empty initial value.
            if self._environment_store is not None and self._environment_restored:
                await self._environment_store.async_save(self._environment_history.snapshot())

        jobs = {
            asyncio.create_task(controller.async_stop(shutdown=self._shutdown_requested),
                                name=f"HEM stop {name}")
            for name, controller in self._controllers()
        }
        jobs.update((
            asyncio.create_task(async_stop_wake(self.hass, self.entry.entry_id),
                                name="HEM stop wake alarm"),
            asyncio.create_task(flush_environment(), name="HEM stop environment history"),
            *self._tasks, *self._startup_tasks,
        ))
        self._stop_pending.update(jobs)
        done, pending = await asyncio.wait(jobs, timeout=STOP_TIMEOUT_SECONDS)
        complete = not pending and not self._quiesce_failed
        if pending:
            _LOGGER.error(
                "HEM cleanup exceeded %.1fs; replacement is blocked. Pending: %s",
                STOP_TIMEOUT_SECONDS, sorted(task.get_name() for task in pending),
            )
            for task in pending:
                task.cancel()
            cancelled, pending = await asyncio.wait(pending, timeout=STOP_CANCEL_GRACE_SECONDS)
            done.update(cancelled)
        for task in done:
            self._stop_pending.discard(task)
            if not task.cancelled() and (error := task.exception()) is not None:
                complete = False
                _LOGGER.error("HEM cleanup task %s failed: %r", task.get_name(), error)
        for task in pending:
            # Retain late tasks and consume their result. Never start a new
            # manager over a writer whose durable completion is uncertain.
            def finished(result):
                self._stop_pending.discard(result)
                if not result.cancelled() and (error := result.exception()) is not None:
                    _LOGGER.error("Late HEM cleanup failed: %r", error)
            task.add_done_callback(finished)
        self._tasks.difference_update(done)
        self._startup_tasks.difference_update(done)
        if self._stop_listener_unsub is not None and not pending:
            self._stop_listener_unsub()
            self._stop_listener_unsub = None
        return complete

    def _targets_in_room(self, configured: list[str], area_id: str) -> list[str]:
        """Only configured room outputs or explicitly unassigned/general ones."""
        return [
            entity_id for entity_id in configured
            if (area := entity_area(self.hass, entity_id)) is None or area == area_id
        ]

    async def async_announce_device_nonresponse(self, spec: Any, pending: dict) -> None:
        """One warning for a controller-journaled unconfirmed command episode."""
        from .device_faults import async_announce_nonresponse
        await async_announce_nonresponse(self, spec, pending)

    async def async_announce(
        self, *, language: str | None = None, channels: str = "both",
        areas: list[str] | None = None,
    ) -> dict[str, Any]:
        """Deliver current recommendations, never operate motorized windows."""
        if getattr(self, "_stopping", False) or not delivery_allowed(self.hass):
            return {"submitted": 0, "reason": "Home Assistant is not running"}
        config = self.settings
        speech = (channels in ("tts", "both")) if channels != "auto" else bool(config.get(CONF_AUTO_TTS))
        visual = (channels in ("notification", "both")) if channels != "auto" else bool(config.get(CONF_AUTO_NOTIFY))
        if not speech and not visual:
            return {"submitted": 0, "reason": "Both automatic channels are disabled"}
        all_notices=(*self.plan.recommendations,*self.plan.climate_recommendations)
        if not all_notices:
            return {"submitted": 0, "reason": "No actionable window recommendations"}

        localized = self.get_language(language)
        requested_language = config.get(CONF_LANGUAGE, "auto") if language is None else language
        sent = 0
        errors: list[str] = []
        waiter = getattr(self,"window_open_wait",None)
        close_cooldown = getattr(self, "window_close_cooldown", None)
        for rec in all_notices:
            if getattr(self, "_stopping", False) or not delivery_allowed(self.hass):
                break
            if areas is not None and rec.area_id not in areas:
                continue
            # Other rooms may have changed during the preceding room's
            # awaited delivery. Use only the still-current request and values.
            current = next((item for item in
                            (*self.plan.recommendations,*self.plan.climate_recommendations)
                            if item.area_id == rec.area_id
                            and item.action_signature == rec.action_signature
                            and item.reason_signature == rec.reason_signature),None)
            if current is None:
                continue
            rec = current

            def close_is_current():
                # A user may open a window while an older CLOSE is waiting
                # for AI or another output. Recheck at each transport boundary.
                if rec.action != "close":
                    return True
                if close_cooldown is not None and close_cooldown.blocks(rec.area_id):
                    return False
                return any(item.action_signature == rec.action_signature
                           and item.reason_signature == rec.reason_signature
                           for item in (*self.plan.recommendations,
                                        *self.plan.climate_recommendations))

            if not close_is_current():
                continue
            should_announce = getattr(waiter, "should_announce", None)
            if channels == "auto" and callable(should_announce) and not should_announce(rec):
                continue
            if waiter is not None:
                waiter.begin_submission(rec)
            delivery_rec = rec
            announcement_request = getattr(waiter, "announcement_request", None)
            if channels == "auto" and callable(announcement_request):
                delivery_rec = announcement_request(rec)
            title, message = announcement(delivery_rec, localized)
            prefer_hub = bool(config.get(CONF_HUB, False))
            # Send the complete factual request to Hub with the explicit HEM
            # AI choice. Hub owns rewriting and its original-text fallback.
            # Local short rewriting remains inappropriate for a long caution
            # list or a response deadline and is skipped on that direct path.
            guarded_request = bool(getattr(delivery_rec,"cautions",()) or
                                   getattr(delivery_rec,"wait_seconds",0) or
                                   getattr(delivery_rec,"wait_devices",()))
            use_ai = ai_effectively_enabled(config)
            agent = str(config.get(CONF_AI_AGENT, DEFAULT_AGENT) or DEFAULT_AGENT)

            # Hub performs its own optional AI rewrite. An explicit boolean
            # makes this single setting authoritative over Hub defaults.
            if prefer_hub:
                hub_payload = make_hub_payload(
                    delivery_rec, title, message, speech=speech, visual=visual,
                    language=localized, use_ai=use_ai, agent_id=agent,
                )
                if hub_available(self.hass):
                    # Hub is the delivery authority while running, including
                    # its own routing failures and queue rejections. Never send
                    # duplicate or unwanted HA notifications in these cases.
                    if await async_submit_hub(self.hass, hub_payload):
                        sent += 1
                        if waiter is not None:
                            waiter.submitted(rec)
                    else:
                        if waiter is not None:
                            waiter.submission_failed(rec)
                        errors.append(
                            f"Announcement Hub did not queue the announcement for "
                            f"{rec.area_name}; routing and recovery belong to Hub"
                        )
                    continue

            # Only an unavailable or disabled Hub allows local HA delivery.
            # If Hub was running but rejected the job, we already continued.
            notify_targets = (
                self._targets_in_room(config.get(CONF_NOTIFY_TARGETS, []), rec.area_id)
                if visual else []
            )
            tts_engine = config.get(CONF_TTS_ENGINE) if speech else None
            tts_players = (
                self._targets_in_room(config.get(CONF_MEDIA_PLAYERS, []), rec.area_id)
                if speech and tts_engine else []
            )
            can_notify = bool(
                notify_targets and self.hass.services.has_service("notify", "send_message")
            )
            can_speak = bool(
                tts_engine and tts_players and self.hass.services.has_service("tts", "speak")
            )
            # HA persistent notifications are the final visual fallback only
            # when Hub is not configured/running for this call.
            system_available = bool(
                self.hass.services.has_service("persistent_notification", "create")
            )
            if use_ai and not guarded_request and (can_notify or can_speak or (prefer_hub and system_available)):
                message = await async_rewrite_announcement(
                    self.hass, delivery_rec, message, localized, agent,
                )

            if not close_is_current():
                if waiter is not None:
                    waiter.submission_failed(rec)
                continue

            dispatched = False
            if can_notify:
                try:
                    await async_call_notification(self.hass,
                        "notify", "send_message", {"message": message, "title": title},
                        target={"entity_id": notify_targets},
                    )
                    sent += 1
                    dispatched = True
                except Exception as ex:
                    _LOGGER.warning("Direct notification failed: %s", ex)
                    errors.append(str(ex))

            if can_speak and close_is_current():
                try:
                    data: dict[str, Any] = {
                        "media_player_entity_id": tts_players, "message": message,
                        "language": tts_language(
                            self.hass, tts_engine, requested_language,
                            text_language=localized,
                        ),
                    }
                    await async_call_notification(self.hass,
                        "tts", "speak", data,
                        target={"entity_id": tts_engine},
                    )
                    sent += 1
                    dispatched = True
                except Exception as ex:
                    _LOGGER.warning("Direct TTS failed: %s", ex)
                    errors.append(str(ex))

            if not dispatched and (prefer_hub or visual) and close_is_current():
                # Update one notification per room rather than stacking alerts.
                if await async_system_notification(
                    self.hass, title, message, rec.area_id
                ):
                    sent += 1
                    dispatched = True
            if not dispatched and not close_is_current():
                if waiter is not None:
                    waiter.submission_failed(rec)
                continue
            if not dispatched:
                if waiter is not None:
                    waiter.submission_failed(rec)
                errors.append(
                    f"No available Home Assistant fallback output for {rec.area_name}"
                )
            elif waiter is not None:
                waiter.submitted(rec)
        return {"submitted": sent, "errors": errors}
