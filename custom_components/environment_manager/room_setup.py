"""Rooms -> one six-input page per selected room -> general sources -> done.

Drafts are isolated until the final submit. The same route handles initial
setup and Options; operating parameters remain on Home/Room/controller devices.
"""
from __future__ import annotations

from .config_data import mutable_copy as deepcopy
from typing import Any
import math

import probatio
from homeassistant.helpers import area_registry as ar, selector

from .const import (
    CONF_AREAS, CONF_WEATHER, CONF_OUTDOOR, CONF_WARNINGS, CONF_LANGUAGE,
    CONF_NOTIFY_TARGETS, CONF_MEDIA_PLAYERS, CONF_TTS_ENGINE, CONF_AI_AGENT, CONF_HUB,
    CONF_OCCUPANCY_GLOBAL, CONF_ENVIRONMENT_GLOBAL, CONF_USE_MOLD,
    CONF_AWAY_WINDOWS_ALERT, CONF_AWAY_WINDOWS_PERSONS, CONF_AWAY_WINDOWS_DELIVERY,
    CONF_THRESHOLDS, DEFAULT_THRESHOLDS,
    CONF_WINDOW_OPEN_TIMEOUT_MINUTES, DEFAULT_WINDOW_OPEN_TIMEOUT_MINUTES,
    CONF_WINDOW_CLOSE_COOLDOWN_MINUTES, DEFAULT_WINDOW_CLOSE_COOLDOWN_MINUTES,
    MAX_WINDOW_CLOSE_COOLDOWN_MINUTES,
    MAX_WINDOW_OPEN_TIMEOUT_MINUTES,
    CONF_SHOW_ROOM_SMILEYS, CONF_QUIET_HOURS_ENABLED, CONF_QUIET_HOURS_START, CONF_QUIET_HOURS_END,
    DEFAULT_QUIET_HOURS_START, DEFAULT_QUIET_HOURS_END,
)
from . import room_sources as sources


def field(name: str, default: Any):
    return probatio.Optional(name, default=default)


def select(options, multiple=False, translation_key=None):
    config = dict(options=options, multiple=multiple, custom_value=False,
                  mode=selector.SelectSelectorMode.DROPDOWN)
    if translation_key:
        config["translation_key"] = translation_key
    return selector.SelectSelector(selector.SelectSelectorConfig(**config))


def areas(hass: Any) -> list[dict]:
    registry = ar.async_get(hass)
    return sorted(({"value": area.id, "label": area.name}
                   for area in registry.areas.values()), key=lambda item: item["label"].casefold())


def _merge(base, edited, current):
    """Three-way merge: retain unrelated device edits made during this wizard."""
    if base == edited:
        return deepcopy(current)
    if current == base or current == edited:
        return deepcopy(edited)
    if all(isinstance(v, dict) for v in (base, edited, current)):
        out = deepcopy(current)
        absent = object()
        for key in base.keys() | edited.keys():
            b, e, c = base.get(key, absent), edited.get(key, absent), current.get(key, absent)
            if b == e:
                continue
            if e is absent:
                if c != b and c is not absent:
                    raise ValueError("setup_changed")
                out.pop(key, None)
            elif b is absent:
                if c is not absent and c != e:
                    raise ValueError("setup_changed")
                out[key] = deepcopy(e)
            elif c is absent:
                raise ValueError("setup_changed")
            else:
                out[key] = _merge(b, e, c)
        return out
    raise ValueError("setup_changed")


_ROOM_MENU_SLOTS = 64


class RoomSetupMixin:
    """Source selection, never hardware operations or control-method menus."""

    def _start_room_setup(self):
        self._values = deepcopy(self._values)
        self._setup_base = deepcopy(self._values)
        self._setup_order = []
        self._setup_index = 0

    def _room_edit_menu(self):
        """List each selected area directly, using frontend-localized labels.

        Home Assistant menu descriptions translate room_{slot} with the
        corresponding room_{slot}_name placeholder. Never use an HA area name
        as an executable flow step or infer it from an entity ID.
        """
        selected = self._values.get(CONF_AREAS, [])
        registry = ar.async_get(self.hass)
        room_ids = [
            area for area in selected if isinstance(area, str)
            and registry.async_get_area(area) is not None
        ] if isinstance(selected, list) else []
        self._room_menu_ids = list(dict.fromkeys(room_ids))
        count = min(len(self._room_menu_ids), _ROOM_MENU_SLOTS)
        self._room_menu_placeholders = {
            f"room_{index}_name":
                registry.async_get_area(self._room_menu_ids[index]).name
            for index in range(count)
        }
        # If an installation exceeds the available stable slot keys, retain
        # access to the remaining rooms through the old explicit selector.
        return (["choose_rooms", *(f"room_{i}" for i in range(count))]
                + (["select_room"] if len(self._room_menu_ids) > count else [])
                + ["setup_general"])

    async def _open_room_menu_slot(self, index: int):
        room_ids = getattr(self, "_room_menu_ids", [])
        if not 0 <= index < len(room_ids):
            return self.async_abort(reason="setup_area_removed")
        self._edit_room_area = room_ids[index]
        return await self.async_step_edit_room()


    async def async_step_choose_rooms(self, user_input=None):
        """Edit monitored rooms without entering the entire setup wizard."""
        options = areas(self.hass)
        allowed = {item["value"] for item in options}
        selected = self._values.get(CONF_AREAS, [])
        errors = {}
        if user_input is not None:
            chosen = user_input.get(CONF_AREAS, [])
            if (not isinstance(chosen, list) or not chosen
                    or any(not isinstance(x, str) or x not in allowed for x in chosen)):
                errors["base"] = "invalid_setup_rooms"
            else:
                chosen = list(dict.fromkeys(chosen))
                previous = set(self._values.get(CONF_AREAS, []))
                # Revoke automatic grants only for rooms deliberately removed
                # from this monitoring selection. Never disable unrelated
                # pre-existing climate-only rooms on opening this menu.
                removed = previous - set(chosen)
                self._values[CONF_AREAS] = chosen
                if removed:
                    sources.revoke_removed_rooms(self._values, removed)
                return await self._finish()
        return self.async_show_form(
            step_id="choose_rooms", errors=errors,
            data_schema=probatio.Schema({
                probatio.Required(CONF_AREAS, default=[x for x in selected if x in allowed]):
                    select(options, multiple=True)
            }),
        )

    async def async_step_select_room(self, user_input=None):
        """Only previously monitored rooms are offered for source editing."""
        options = [
            item for item in areas(self.hass)
            if item["value"] in self._values.get(CONF_AREAS, [])
        ]
        if not options:
            return await self.async_step_choose_rooms()
        errors = {}
        if user_input is not None:
            chosen = user_input.get("edit_room_area")
            if chosen in {item["value"] for item in options}:
                self._edit_room_area = chosen
                return await self.async_step_edit_room()
            errors["base"] = "invalid_areas"
        return self.async_show_form(
            step_id="select_room", errors=errors,
            data_schema=probatio.Schema({
                probatio.Required("edit_room_area", default=options[0]["value"]):
                    select(options),
            }),
        )

    async def async_step_edit_room(self, user_input=None):
        """All per-room source groups plus occupancy on one page."""
        from .occupancy_policy import room_sensor_choices
        from .room_doors import door_choices
        from .const import CONF_CLIMATE_ROOMS
        area = self._edit_room_area
        registry = ar.async_get(self.hass)
        room = registry.async_get_area(area)
        if room is None or area not in self._values.get(CONF_AREAS, []):
            return self.async_abort(reason="setup_area_removed")
        saved = sources.defaults(self.hass, self._values, area)
        options = sources.choices(self.hass, area, saved)
        climates = self._values.get(CONF_CLIMATE_ROOMS, {})
        prior = climates.get(area, {}) if isinstance(climates, dict) else {}
        prior = prior if isinstance(prior, dict) else {}
        local = prior.get("occupancy_sensors")
        occupancy_default = local if isinstance(local, list) else room_sensor_choices(self.hass, area)
        occupancy_ids = sorted(set(room_sensor_choices(self.hass, area)) | set(
            eid for eid in occupancy_default if isinstance(eid, str)
            and eid in room_sensor_choices(self.hass, area)
        ))
        prior_doors = prior.get("door_sensors")
        door_defaults = prior_doors if isinstance(prior_doors, list) else []
        available_doors = door_choices(self.hass, area, door_defaults)
        door_ids = {item["value"] for item in available_doors}
        door_defaults = [eid for eid in door_defaults if eid in door_ids]
        errors = {}
        if user_input is not None:
            changes = {}
            for group in sources.GROUPS:
                # HA omits a cleared optional multi-select. Cover discovery
                # is a form suggestion, never a reason to restore that list.
                values = user_input.get(group, [] if group == "shades" else saved[group])
                allowed = {item["value"] for item in options[group]}
                if not isinstance(values, list) or any(v not in allowed for v in values):
                    errors[group] = "invalid_room_source"
                else:
                    changes[group] = list(dict.fromkeys(values))
            occupants = user_input.get("occupancy_sensors", occupancy_default)
            if not isinstance(occupants, list) or any(v not in occupancy_ids for v in occupants):
                errors["occupancy_sensors"] = "invalid_room_source"
            doors = user_input.get("door_sensors", [])
            if not isinstance(doors, list) or any(eid not in door_ids for eid in doors):
                errors["door_sensors"] = "invalid_room_source"
            if not errors:
                sources.store_selection(self.hass, self._values, area, changes)
                rooms = self._values.setdefault(CONF_CLIMATE_ROOMS, {})
                updated = dict(rooms.get(area, {}))
                updated["occupancy_sensors"] = list(dict.fromkeys(occupants))
                updated["door_sensors"] = list(dict.fromkeys(doors))
                rooms[area] = updated
                return await self._finish()
        fields = {
            field(group, saved[group]): select(options[group], multiple=True)
            for group in sources.GROUPS
        }
        fields[field("occupancy_sensors", occupancy_default)] = select(
            [{"value": eid, "label": eid} for eid in occupancy_ids], multiple=True
        )
        fields[field("door_sensors", door_defaults)] = select(
            available_doors, multiple=True
        )
        return self.async_show_form(
            step_id="edit_room", errors=errors,
            description_placeholders={"area_name": room.name},
            data_schema=probatio.Schema(fields),
        )

    async def async_step_setup_rooms(self, user_input=None):
        if not hasattr(self, "_setup_base"):
            self._start_room_setup()
        options = areas(self.hass)
        known = {item["value"] for item in options}
        old = self._values.get(CONF_AREAS, [v["value"] for v in options])
        default = [v for v in old if v in known]
        errors = {}
        if user_input is not None:
            value = user_input.get(CONF_AREAS, [])
            if (not isinstance(value, list) or not value
                    or any(not isinstance(v, str) or v not in known for v in value)):
                errors["base"] = "invalid_setup_rooms"
            else:
                self._setup_order = list(dict.fromkeys(value))
                self._setup_index = 0
                sources.restrict_rooms(self._values, self._setup_order)
                return await self.async_step_setup_room_sources()
        return self.async_show_form(step_id="setup_rooms", errors=errors,
            data_schema=probatio.Schema({probatio.Required(CONF_AREAS, default=default):
                                         select(options, multiple=True)}))

    async def async_step_setup_room_sources(self, user_input=None):
        if not self._setup_order or self._setup_index >= len(self._setup_order):
            return await self.async_step_setup_general()
        area = self._setup_order[self._setup_index]
        room = ar.async_get(self.hass).async_get_area(area)
        if room is None:
            return self.async_abort(reason="setup_area_removed")
        saved = sources.defaults(self.hass, self._values, area)
        options = sources.choices(self.hass, area, saved)
        defaults = {group: [e for e in saved[group] if e in {c["value"] for c in options[group]}]
                    for group in sources.GROUPS}
        errors = {}
        if user_input is not None:
            data = {}
            for group in sources.GROUPS:
                # An omitted cover field is an explicit empty selection.
                value = user_input.get(group, [] if group == "shades" else defaults[group])
                allowed = {v["value"] for v in options[group]}
                if (not isinstance(value, list)
                        or any(not isinstance(e, str) or e not in allowed for e in value)):
                    errors[group] = "invalid_room_source"
                else:
                    data[group] = list(dict.fromkeys(value))
            if not errors:
                sources.store_selection(self.hass, self._values, area, data)
                self._setup_index += 1
                if self._setup_index == len(self._setup_order):
                    return await self.async_step_setup_general()
                return await self.async_step_setup_room_sources()
        return self.async_show_form(step_id="setup_room_sources", errors=errors,
            description_placeholders={"area_name": room.name,
                "room_index": str(self._setup_index+1), "room_count": str(len(self._setup_order))},
            data_schema=probatio.Schema({field(group, (user_input or {}).get(group, defaults[group])):
                select(options[group], multiple=True) for group in sources.GROUPS}))

    def _general_options(self):
        from .discovery import outdoor_choices, warning_choices, _device_class
        from .ai_rewrite import conversation_agent_choices
        from .config_flow import _tts_player_options
        from .discovery import entity_area
        state_options = lambda domain: [{"value": s.entity_id, "label": sources.label(self.hass, s.entity_id)}
            for s in self.hass.states.async_all(domain) if sources.native(self.hass, s.entity_id)]
        pres = [{"value": s.entity_id, "label": sources.label(self.hass, s.entity_id)}
                for s in self.hass.states.async_all("binary_sensor")
                if _device_class(self.hass, s) in ("occupancy", "presence")]
        # A selected Number/input_number is an explicit people counter.
        # Numeric sensor counts are offered when their identities describe
        # occupancy; never silently enroll arbitrary temperature sensors.
        pres.extend({
            "value": state.entity_id, "label": sources.label(self.hass, state.entity_id)}
            for domain in ("number", "input_number", "sensor")
            for state in self.hass.states.async_all(domain)
            if sources.native(self.hass, state.entity_id)
            and (domain != "sensor"
                 or _device_class(self.hass, state) in ("occupancy", "presence")
                 or any(word in state.entity_id.lower() for word in (
                    "presence", "occupancy", "occupied", "people_count",
                    "person_count", "persons_count", "home_count", "people_home")))
        )
        room_entities = [{"value": "none", "label": "-"}, *self._room_source_options(self.hass)]
        saved = self._values.get(CONF_OCCUPANCY_GLOBAL, {})
        saved = saved if isinstance(saved, dict) else {}
        available_lists = {item["value"] for item in room_entities}
        for key in ("occupied_rooms_entity", "sleep_rooms_entity"):
            entity = saved.get(key)
            if isinstance(entity, str) and entity and entity not in available_lists:
                room_entities.append({"value": entity, "label": sources.label(self.hass, entity)})
                available_lists.add(entity)
        from .wake_alarm import wake_source_options
        alarm_ids, lead_ids = wake_source_options(
            self.hass, self._values.get(CONF_OCCUPANCY_GLOBAL, {}))
        def optional_entities(ids):
            return [{"value": "none", "label": "-"}, *(
                {"value": eid, "label": sources.label(self.hass, eid)} for eid in ids
                if sources.native(self.hass, eid)
            )]
        env = self._values.get(CONF_ENVIRONMENT_GLOBAL, {})
        retained_pollen = env.get("pollen_entities", ()) if isinstance(env, dict) else ()
        saved_pollen = set(retained_pollen) if isinstance(retained_pollen, (list, tuple)) else set()
        if isinstance(env, dict) and isinstance(env.get("pollen_entity"), str):
            saved_pollen.add(env["pollen_entity"])
        # A provider's entity_id is not evidence of its measurement kind.
        # Make all currently numeric, class-compatible sensor indices eligible
        # for explicit opt-in, including translated names (e.g. birch_index).
        # Exclude established incompatible physical measurements; choosing an
        # index never changes the device or enrolls an actuator.
        def pollen_candidate(state):
            if not sources.native(self.hass, state.entity_id):
                return False
            forbidden = {"temperature", "humidity", "pressure", "battery",
                         "power", "energy", "current", "voltage", "distance",
                         "duration", "gas", "carbon_dioxide", "pm25", "pm10",
                         "volatile_organic_compounds", "illuminance", "wind_speed"}
            if _device_class(self.hass, state) in forbidden:
                return False
            if state.state in ("unknown", "unavailable"):
                return False
            try:
                index = float(state.state)
            except (TypeError, ValueError, OverflowError):
                return False
            return math.isfinite(index) and 0 <= index <= 100
        pollen = [{"value": s.entity_id, "label": sources.label(self.hass, s.entity_id)}
                  for s in self.hass.states.async_all("sensor") if pollen_candidate(s)]
        # A previously saved sensor is only offered as a carried-over value,
        # even when its integration vanished. This permits unrelated Home
        # settings to save, but new missing IDs are never selectable.
        existing_pollen = {item["value"] for item in pollen}
        for entity_id in sorted(saved_pollen):
            if (isinstance(entity_id, str) and entity_id.startswith("sensor.")
                    and entity_id not in existing_pollen):
                pollen.append({"value": entity_id,
                               "label": sources.label(self.hass, entity_id)
                               + " · unavailable / check source"})
                existing_pollen.add(entity_id)
        from .hub_delivery import hub_installed
        if hub_installed(self.hass):
            from .away_windows import DELIVERY_CHANNELS
            away_options = {
                CONF_AWAY_WINDOWS_PERSONS: state_options("person"),
                CONF_AWAY_WINDOWS_DELIVERY: list(DELIVERY_CHANNELS),
            }
        else:
            away_options = {}
        result = {
            **away_options,
            CONF_WEATHER: state_options("weather"),
            CONF_OUTDOOR: outdoor_choices(self.hass, self._values.get(CONF_AREAS, [])),
            CONF_WARNINGS: warning_choices(self.hass),
            # Room-bound presence belongs to the room editor; only genuinely
            # unassigned/global presence can be a Home tracker.
            "general_home_trackers": [
                *state_options("person"), *state_options("device_tracker"),
                *(item for item in pres if entity_area(self.hass, item["value"]) is None),
                *(item for item in (
                    {"value": eid, "label": sources.label(self.hass, eid)}
                    for eid in saved.get("home_trackers", [])
                    if isinstance(eid, str) and sources.native(self.hass, eid)
                ) if item["value"] not in {
                    x["value"] for x in [
                        *state_options("person"), *state_options("device_tracker"),
                        *(p for p in pres if entity_area(self.hass, p["value"]) is None),
                    ]
                }),
            ],
            "general_occupied_rooms_entity": room_entities,
            "general_sleep_rooms_entity": room_entities,
            "general_wake_alarm_entity": optional_entities(alarm_ids),
            "general_wake_lead_minutes_entity": optional_entities(lead_ids),
            "pollen_entities": pollen,
            CONF_NOTIFY_TARGETS: state_options("notify"),
            CONF_MEDIA_PLAYERS: _tts_player_options(self.hass),
            CONF_TTS_ENGINE: [{"value": "none", "label": "-"}, *state_options("tts")],
            CONF_AI_AGENT: conversation_agent_choices(self.hass, self._values.get(CONF_AI_AGENT)),
        }
        # Preserve already-saved references only, without allowing the user
        # to invent new IDs or bypass normal discovery for new selections.
        saved_sources = {
            CONF_WEATHER: self._values.get(CONF_WEATHER, []),
            CONF_OUTDOOR: self._values.get(CONF_OUTDOOR, []),
            CONF_WARNINGS: self._values.get(CONF_WARNINGS, []),
            CONF_NOTIFY_TARGETS: self._values.get(CONF_NOTIFY_TARGETS, []),
            CONF_MEDIA_PLAYERS: self._values.get(CONF_MEDIA_PLAYERS, []),
            "general_home_trackers": saved.get("home_trackers", []),
        }
        for key, retained in saved_sources.items():
            if not isinstance(retained, list):
                continue
            available = {item["value"] for item in result.get(key, []) if isinstance(item, dict)}
            for entity_id in retained:
                if (isinstance(entity_id, str) and "." in entity_id
                        and entity_id not in available):
                    result[key].append({"value": entity_id,
                        "label": sources.label(self.hass, entity_id) + " · unavailable / saved"})
                    available.add(entity_id)
        for items in result.values():
            for item in items:
                # Translated static SelectSelector options use string keys;
                # HA person/entity choices use label dictionaries.
                if not isinstance(item, dict):
                    continue
                entity = item["value"]
                if self.hass.states.get(entity) is not None:
                    item["label"] = sources.label(self.hass, entity)
        return result

    async def async_step_setup_general(self, user_input=None):
        from .languages import SUPPORTED_LANGUAGE_TAGS, normalize_announcement_language
        from .ai_rewrite import DEFAULT_AGENT
        if self._setup_index < len(self._setup_order):
            return await self.async_step_setup_room_sources()
        old = self._values.get(CONF_OCCUPANCY_GLOBAL, {})
        old = old if isinstance(old, dict) else {}
        options = self._general_options()
        proximity_choices = {item["value"]: item for item in options["general_home_trackers"]
                             if item["value"].startswith(("person.", "device_tracker."))}
        for entity in old.get("proximity_trackers", []):
            if isinstance(entity, str) and entity.startswith(("person.", "device_tracker.")):
                proximity_choices.setdefault(entity, {"value": entity, "label": entity})
        options["general_proximity_trackers"] = list(proximity_choices.values())
        from .room_sources import label, native
        # The two lists intentionally accept switches, helpers and other
        # actual HA entities exposing an exact on/off state.
        away_fields = ("general_away_when_on", "general_away_when_off")
        live_choices = {
            state.entity_id: label(self.hass, state.entity_id)
            for state in self.hass.states.async_all()
            if state.state in ("on", "off") and native(self.hass, state.entity_id)
        }
        for away_field in away_fields:
            retained = old.get(away_field.removeprefix("general_"))
            choices = dict(live_choices)
            for entity in retained if isinstance(retained, list) else ():
                if isinstance(entity, str) and "." in entity and native(self.hass, entity):
                    choices.setdefault(entity, label(self.hass, entity))
            options[away_field] = sorted(
                ({"value": entity, "label": title} for entity, title in choices.items()),
                key=lambda option: (option["label"].casefold(), option["value"]),
            )
        env = self._values.get(CONF_ENVIRONMENT_GLOBAL, {})
        env = env if isinstance(env, dict) else {}
        limits = self._values.get(CONF_THRESHOLDS, {})
        limits = limits if isinstance(limits, dict) else {}
        saved_pollen = env.get("pollen_entities") if isinstance(env, dict) else None
        if not isinstance(saved_pollen, list):
            legacy = env.get("pollen_entity") if isinstance(env, dict) else None
            saved_pollen = [legacy] if isinstance(legacy, str) and legacy else None
        # First-setup defaults must not select an index that cannot be
        # interpreted on the configured provider scale. An unknown/invalid
        # scale is not evidence that any sensor is a suitable pollen source.
        try:
            first_pollen_max = float(env.get("pollen_max_scale", 5))
        except (ValueError, TypeError, OverflowError):
            first_pollen_max = float("nan")
        if not math.isfinite(first_pollen_max) or first_pollen_max < 1:
            first_pollen_max = 0
        defaults = {
            CONF_WEATHER: self._values.get(CONF_WEATHER, [x["value"] for x in options[CONF_WEATHER]]),
            # Discovery proves a supported measurement kind, not that a
            # source measures outdoor air. Require an explicit first choice;
            # preserve every existing list, including an intentionally empty one.
            CONF_OUTDOOR: self._values.get(CONF_OUTDOOR, []),
            CONF_WARNINGS: self._values.get(CONF_WARNINGS, []),
            CONF_NOTIFY_TARGETS: self._values.get(CONF_NOTIFY_TARGETS, []),
            CONF_MEDIA_PLAYERS: self._values.get(CONF_MEDIA_PLAYERS, []),
            CONF_TTS_ENGINE: self._values.get(CONF_TTS_ENGINE) or "none",
            CONF_AI_AGENT: self._values.get(CONF_AI_AGENT) or DEFAULT_AGENT,
            CONF_LANGUAGE: (normalize_announcement_language(
                self._values.get(CONF_LANGUAGE, "auto")) or "auto").lower(),
            CONF_WINDOW_OPEN_TIMEOUT_MINUTES: self._values.get(
                CONF_WINDOW_OPEN_TIMEOUT_MINUTES, DEFAULT_WINDOW_OPEN_TIMEOUT_MINUTES),
            CONF_WINDOW_CLOSE_COOLDOWN_MINUTES: self._values.get(
                CONF_WINDOW_CLOSE_COOLDOWN_MINUTES, DEFAULT_WINDOW_CLOSE_COOLDOWN_MINUTES),
            CONF_SHOW_ROOM_SMILEYS: self._values.get(CONF_SHOW_ROOM_SMILEYS, True),
            CONF_QUIET_HOURS_ENABLED: self._values.get(CONF_QUIET_HOURS_ENABLED, False),
            CONF_QUIET_HOURS_START: self._values.get(CONF_QUIET_HOURS_START, DEFAULT_QUIET_HOURS_START),
            CONF_QUIET_HOURS_END: self._values.get(CONF_QUIET_HOURS_END, DEFAULT_QUIET_HOURS_END),
            CONF_USE_MOLD: self._values.get(CONF_USE_MOLD, False),
            CONF_AWAY_WINDOWS_ALERT: self._values.get(CONF_AWAY_WINDOWS_ALERT, False),
            CONF_AWAY_WINDOWS_PERSONS: self._values.get(CONF_AWAY_WINDOWS_PERSONS, []),
            CONF_AWAY_WINDOWS_DELIVERY: self._values.get(CONF_AWAY_WINDOWS_DELIVERY, ["mobile_notification"]),
            # Additional numeric candidates are offered for explicit selection,
            # never auto-enrolled as pollen on an existing or fresh install.
            # Preserve legacy first-setup auto-selection only for verified
            # candidates whose identity explicitly indicates pollen.
            "pollen_entities": saved_pollen if saved_pollen is not None else [
                x["value"] for x in options["pollen_entities"]
                if "pollen" in x["value"].casefold()
                and (reading := self.hass.states.get(x["value"])) is not None
                and not reading.attributes.get("restored")
                and reading.state not in ("unknown", "unavailable")
                and float(reading.state) <= first_pollen_max
            ],
            CONF_HUB: bool(self._values.get(CONF_HUB, False)),
            "general_proximity_trackers": old.get("proximity_trackers", []),
            "general_occupied_radius_m": old.get("occupied_radius_m", 0),
            "general_arrival_radius_m": old.get("arrival_radius_m", 0),
            "general_home_trackers": old.get("home_trackers", []),
            **{field: [entity for entity in old.get(field.removeprefix("general_"), [])
                       if entity in {choice["value"] for choice in options[field]}]
               if isinstance(old.get(field.removeprefix("general_"), []), list) else []
               for field in away_fields},
            "general_away_cooldown_minutes": old.get("away_cooldown_minutes", 10),
            "general_source_stale_minutes": old.get("source_stale_minutes", 240),
            "general_source_freshness_mode": old.get("source_freshness_mode", "auto"),
            "global_threshold_max_age_mode": limits.get("max_age_mode", "auto"),
            "general_home_policy": old.get("home_policy", "any_home"),
            "general_wake_alarm_entity": old.get("wake_alarm_entity") or "none",
            "general_wake_lead_minutes_entity": old.get("wake_lead_minutes_entity") or "none",
            "pollen_high_from": env.get("pollen_high_from", 3),
            "pollen_max_scale": env.get("pollen_max_scale", 5),
            "pollen_avoid_ventilation": env.get("pollen_avoid_ventilation", False),
            **{f"global_threshold_{key}": limits.get(key, default)
               for key, default in DEFAULT_THRESHOLDS.items()},
            **{f"general_{prefix}_rooms_entity": old.get(f"{prefix}_rooms_entity") or "none"
               for prefix in ("occupied", "sleep")},
            **{f"general_{prefix}_rooms_attribute": old.get(f"{prefix}_rooms_attribute") or "__state__"
               for prefix in ("occupied", "sleep")},
        }
        multi = {CONF_WEATHER, CONF_OUTDOOR, CONF_WARNINGS, CONF_NOTIFY_TARGETS, CONF_MEDIA_PLAYERS,
                 "general_home_trackers", "general_proximity_trackers", "pollen_entities", *away_fields,
                  CONF_AWAY_WINDOWS_PERSONS, CONF_AWAY_WINDOWS_DELIVERY}
        errors = {}
        value = {**defaults, **(user_input or {})}
        from .discovery import is_pressure_sensor
        if isinstance(value[CONF_OUTDOOR], list):
            # Retire only positively identified pressure inputs from this
            # draft; keep every other selection for the normal validation.
            value[CONF_OUTDOOR] = [entity for entity in value[CONF_OUTDOOR]
                                   if not is_pressure_sensor(self.hass, entity)]
        # Announcement text supports every HEM locale, independently of the
        # selected TTS provider. Lowercase keys use HA's translated selector;
        # new choices use canonical tags while existing provider-region tags
        # remain intact when the announcement-language choice is unchanged.
        language_choices = ["auto", *(tag.lower() for tag in SUPPORTED_LANGUAGE_TAGS)]
        language = normalize_announcement_language(value[CONF_LANGUAGE])
        if language is not None:
            value[CONF_LANGUAGE] = language.lower()
        if user_input is not None:
            from .quiet_hours import parse_clock
            quiet_start = parse_clock(value[CONF_QUIET_HOURS_START])
            quiet_end = parse_clock(value[CONF_QUIET_HOURS_END])
            if type(value[CONF_QUIET_HOURS_ENABLED]) is not bool:
                errors[CONF_QUIET_HOURS_ENABLED] = "invalid_quiet_hours"
            if quiet_start is None:
                errors[CONF_QUIET_HOURS_START] = "invalid_quiet_hours"
            if quiet_end is None or (value[CONF_QUIET_HOURS_ENABLED] is True
                                     and quiet_start is not None and quiet_start == quiet_end):
                errors[CONF_QUIET_HOURS_END] = "invalid_quiet_hours"
            for key, items in options.items():
                # Older cached/test option providers can still advertise the
                # retired Home room sensor selector; never require or save it.
                if key == "general_room_occupancy_sensors":
                    continue
                allowed = {i["value"] if isinstance(i, dict) else i for i in items}
                vals = value[key] if key in multi else [value[key]]
                if (not isinstance(vals, list) or any(not isinstance(v, str) or v not in allowed for v in vals)):
                    errors[key] = "invalid_room_source"
            if language is None:
                errors[CONF_LANGUAGE] = "invalid_room_source"
            raw_window_timeout = value[CONF_WINDOW_OPEN_TIMEOUT_MINUTES]
            try:
                window_timeout = float(raw_window_timeout)
            except (TypeError, ValueError, OverflowError):
                window_timeout = float("nan")
            if (isinstance(raw_window_timeout, bool) or not math.isfinite(window_timeout)
                    or not window_timeout.is_integer()
                    or not 0 <= window_timeout <= MAX_WINDOW_OPEN_TIMEOUT_MINUTES):
                errors[CONF_WINDOW_OPEN_TIMEOUT_MINUTES] = "invalid_room_source"
            raw_close_cooldown = value[CONF_WINDOW_CLOSE_COOLDOWN_MINUTES]
            try:
                close_cooldown = float(raw_close_cooldown)
            except (TypeError, ValueError, OverflowError):
                close_cooldown = float("nan")
            if (isinstance(raw_close_cooldown, bool) or not math.isfinite(close_cooldown)
                    or not close_cooldown.is_integer()
                    or not 0 <= close_cooldown <= MAX_WINDOW_CLOSE_COOLDOWN_MINUTES):
                errors[CONF_WINDOW_CLOSE_COOLDOWN_MINUTES] = "invalid_room_source"
            if ((value["general_wake_alarm_entity"] == "none") !=
                    (value["general_wake_lead_minutes_entity"] == "none")):
                errors["general_wake_lead_minutes_entity"] = "wake_sources_pair"
            if type(value[CONF_SHOW_ROOM_SMILEYS]) is not bool:
                errors[CONF_SHOW_ROOM_SMILEYS] = "invalid_room_source"
            if type(value[CONF_USE_MOLD]) is not bool:
                errors[CONF_USE_MOLD] = "invalid_room_source"
            if type(value[CONF_AWAY_WINDOWS_ALERT]) is not bool:
                errors[CONF_AWAY_WINDOWS_ALERT] = "invalid_room_source"
            from .hub_delivery import hub_installed
            if hub_installed(self.hass) and value[CONF_AWAY_WINDOWS_ALERT] is True:
                if (not value.get(CONF_AWAY_WINDOWS_PERSONS)
                        or not value.get(CONF_AWAY_WINDOWS_DELIVERY)):
                    errors["base"] = "invalid_away_windows_recipients"
            try:
                away_cooldown = float(value["general_away_cooldown_minutes"])
            except (TypeError, ValueError, OverflowError):
                errors["general_away_cooldown_minutes"] = "invalid_room_source"
            else:
                if not 0 <= away_cooldown <= 240:
                    errors["general_away_cooldown_minutes"] = "invalid_room_source"
            radii = {}
            for key in ("occupied_radius_m", "arrival_radius_m"):
                raw = value["general_" + key]
                if (isinstance(raw, bool) or not isinstance(raw, (int, float))
                        or not 0 <= raw <= 1_000_000 or int(raw) != raw):
                    errors["general_" + key] = "invalid_room_source"
                else:
                    radii[key] = int(raw)
            # An empty tracker selection suspends proximity while retaining
            # the configured radii for a future selection.
            if value["general_home_policy"] not in ("any_home", "all_home"):
                errors["general_home_policy"] = "invalid_room_source"
            try:
                source_age = float(value["general_source_stale_minutes"])
            except (TypeError, ValueError, OverflowError):
                source_age = float("nan")
            if not math.isfinite(source_age) or not 10 <= source_age <= 1440:
                errors["general_source_stale_minutes"] = "invalid_room_source"
            if value["general_source_freshness_mode"] not in ("auto", "custom"):
                errors["general_source_freshness_mode"] = "invalid_room_source"
            if value["global_threshold_max_age_mode"] not in ("auto", "custom"):
                errors["global_threshold_max_age_mode"] = "invalid_room_source"
            try:
                pollen_high = float(value["pollen_high_from"])
                pollen_max = float(value["pollen_max_scale"])
            except (TypeError, ValueError, OverflowError):
                pollen_high = pollen_max = float("nan")
            valid_pollen_scale = (all(math.isfinite(v) for v in (pollen_high, pollen_max))
                                  and 0 <= pollen_high <= pollen_max <= 100 and pollen_max >= 1)
            # A previously saved invalid scale may be retained, unchanged,
            # while repairing unrelated Home settings. It remains unusable by
            # the pollen runtime until explicitly corrected; no invalid new
            # scale or sensor may be submitted.
            previous_scale = env.get("pollen_max_scale", 5)
            previous_threshold = env.get("pollen_high_from", 3)
            retained_invalid = (not valid_pollen_scale
                                and value["pollen_max_scale"] == previous_scale
                                and value["pollen_high_from"] == previous_threshold)
            if not valid_pollen_scale and not retained_invalid:
                errors["pollen_high_from"] = "invalid_room_source"
            if valid_pollen_scale:
                previous_selected = set(saved_pollen or [])
                for selected_id in value["pollen_entities"]:
                    if selected_id in previous_selected:
                        continue  # Carry-over is allowed even if unavailable.
                    state = self.hass.states.get(selected_id)
                    try:
                        index = float(state.state) if state is not None else float("nan")
                    except (ValueError, TypeError, OverflowError):
                        index = float("nan")
                    # Same numeric index/scale boundaries as pollen_reading.
                    if not math.isfinite(index) or not 0 <= index <= pollen_max:
                        errors["pollen_entities"] = "invalid_room_source"
                        break
            elif any(item not in set(saved_pollen or []) for item in value["pollen_entities"]):
                errors["pollen_entities"] = "invalid_room_source"
            if type(value["pollen_avoid_ventilation"]) is not bool:
                errors["pollen_avoid_ventilation"] = "invalid_room_source"
            # All previously separate global thresholds share this exact
            # one General settings form. Validate every limit before saving.
            checked_limits = {}
            for name, default in DEFAULT_THRESHOLDS.items():
                key = f"global_threshold_{name}"
                try:
                    observed = float(value[key])
                except (ValueError, TypeError, OverflowError):
                    observed = float("nan")
                low = -40 if name in ("min_outdoor_temp", "max_outdoor_temp") else 1
                high = (100 if name in ("indoor_mold", "indoor_humidity")
                        else 100000 if name == "max_age_minutes" else 10000)
                if not math.isfinite(observed) or not low <= observed <= high:
                    errors[key] = "invalid_room_source"
                else:
                    checked_limits[name] = observed
            if (len(checked_limits) == len(DEFAULT_THRESHOLDS)
                    and checked_limits["min_outdoor_temp"] >= checked_limits["max_outdoor_temp"]):
                errors["global_threshold_min_outdoor_temp"] = "temperature_range"
            from .hub_delivery import hub_installed
            if CONF_HUB in user_input and (type(value[CONF_HUB]) is not bool
                    or value[CONF_HUB] and not hub_installed(self.hass)):
                errors[CONF_HUB] = "invalid_room_source"
            # General settings is a single page. Dependent values are normalized
            # on submit instead of showing the exact same page a second time.
            for prefix in ("occupied", "sleep"):
                entity_key, attr_key = f"general_{prefix}_rooms_entity", f"general_{prefix}_rooms_attribute"
                entity = value[entity_key]
                if entity == "none":
                    value[attr_key] = "__state__"
                    continue
                attrs = self._room_attribute_options(self.hass, entity)
                allowed = {a["value"] for a in attrs}
                if entity == old.get(f"{prefix}_rooms_entity"):
                    allowed.add(old.get(f"{prefix}_rooms_attribute") or "__state__")
                if value[attr_key] not in allowed:
                    errors[attr_key] = "general_invalid_attribute"
            if not errors:
                # No implicit activation; preserve previously configured policies.
                for key in (CONF_WEATHER, CONF_OUTDOOR, CONF_WARNINGS, CONF_NOTIFY_TARGETS, CONF_MEDIA_PLAYERS):
                    self._values[key] = list(dict.fromkeys(value[key]))
                self._values[CONF_TTS_ENGINE] = None if value[CONF_TTS_ENGINE] == "none" else value[CONF_TTS_ENGINE]
                self._values[CONF_AI_AGENT] = value[CONF_AI_AGENT]
                from .hub_delivery import hub_installed
                self._values[CONF_HUB] = bool(value.get(CONF_HUB, False) and hub_installed(self.hass))
                previous_language = self._values.get(CONF_LANGUAGE)
                self._values[CONF_LANGUAGE] = (
                    previous_language if language != "auto"
                    and normalize_announcement_language(previous_language) == language
                    else language
                )
                self._values[CONF_WINDOW_OPEN_TIMEOUT_MINUTES] = int(window_timeout)
                self._values[CONF_WINDOW_CLOSE_COOLDOWN_MINUTES] = int(close_cooldown)
                self._values[CONF_QUIET_HOURS_ENABLED] = value[CONF_QUIET_HOURS_ENABLED]
                self._values[CONF_QUIET_HOURS_START] = quiet_start.isoformat()
                self._values[CONF_QUIET_HOURS_END] = quiet_end.isoformat()
                self._values[CONF_SHOW_ROOM_SMILEYS] = value[CONF_SHOW_ROOM_SMILEYS]
                self._values[CONF_USE_MOLD] = value[CONF_USE_MOLD]
                self._values[CONF_AWAY_WINDOWS_ALERT] = value[CONF_AWAY_WINDOWS_ALERT]
                from .hub_delivery import hub_installed
                if hub_installed(self.hass):
                    self._values[CONF_AWAY_WINDOWS_PERSONS] = list(dict.fromkeys(
                        value[CONF_AWAY_WINDOWS_PERSONS]))
                    self._values[CONF_AWAY_WINDOWS_DELIVERY] = list(dict.fromkeys(
                        value[CONF_AWAY_WINDOWS_DELIVERY]))
                for area in self._setup_order:
                    calibration = self._values.setdefault("mold_rooms", {}).setdefault(area, {})
                    previous_weather = calibration.get("outdoor_weather_entity")
                    if previous_weather not in self._values[CONF_WEATHER]:
                        calibration["outdoor_weather_entity"] = (self._values[CONF_WEATHER][0]
                            if len(self._values[CONF_WEATHER]) == 1 else None)
                        if previous_weather:
                            for key in ("calibration_factor", "calibrated_at"):
                                calibration.pop(key, None)
                global_env = self._values.setdefault(CONF_ENVIRONMENT_GLOBAL, {})
                global_env["pollen_entities"] = list(dict.fromkeys(value["pollen_entities"]))
                global_env["pollen_entity"] = (
                    global_env["pollen_entities"][0] if global_env["pollen_entities"] else None)
                global_env["pollen_high_from"] = pollen_high
                global_env["pollen_max_scale"] = pollen_max
                global_env["pollen_avoid_ventilation"] = value["pollen_avoid_ventilation"]
                checked_limits["max_age_mode"] = value["global_threshold_max_age_mode"]
                self._values[CONF_THRESHOLDS] = checked_limits
                occupancy = deepcopy(old)
                occupancy.update(radii)
                occupancy["proximity_trackers"] = list(dict.fromkeys(value["general_proximity_trackers"]))
                occupancy["home_trackers"] = list(dict.fromkeys(value["general_home_trackers"]))
                for away_field in away_fields:
                    occupancy[away_field.removeprefix("general_")] = list(dict.fromkeys(value[away_field]))
                occupancy["away_cooldown_minutes"] = float(value["general_away_cooldown_minutes"])
                occupancy["source_stale_minutes"] = source_age
                occupancy["source_freshness_mode"] = value["general_source_freshness_mode"]
                for name in ("wake_alarm_entity", "wake_lead_minutes_entity"):
                    occupancy[name] = None if value["general_" + name] == "none" else value["general_" + name]
                occupancy["home_policy"] = value["general_home_policy"]
                for prefix in ("occupied", "sleep"):
                    entity = value[f"general_{prefix}_rooms_entity"]
                    attr = value[f"general_{prefix}_rooms_attribute"]
                    occupancy[prefix+"_rooms_entity"] = None if entity == "none" else entity
                    occupancy[prefix+"_rooms_attribute"] = "" if attr == "__state__" else attr
                self._values[CONF_OCCUPANCY_GLOBAL] = occupancy
                # Keep changes in the draft. Options and native Reconfigure
                # each merge against the latest entry exactly once in _finish;
                # a native ConfigFlow intentionally has no self.config_entry.
                return await self._finish()
        fields = {}
        for key in (CONF_WEATHER, CONF_OUTDOOR, CONF_WARNINGS,
                    "general_home_trackers", *away_fields, "general_proximity_trackers", "general_occupied_rooms_entity", "general_sleep_rooms_entity",
                    "general_wake_alarm_entity", "general_wake_lead_minutes_entity",
                    "pollen_entities", CONF_NOTIFY_TARGETS, CONF_MEDIA_PLAYERS, CONF_TTS_ENGINE, CONF_AI_AGENT):
            fields[field(key, value[key])] = select(options[key], multiple=key in multi)
            if key in ("general_occupied_rooms_entity", "general_sleep_rooms_entity"):
                attr_key = key.removesuffix("entity") + "attribute"
                # Offer the union of relevant attributes from all room-list
                # candidates so entity + attribute can be chosen on this one page.
                attrs_by_value = {a["value"]: a for a in
                                  self._room_attribute_options(self.hass, None)}
                for candidate in options[key]:
                    entity_id = candidate["value"]
                    if entity_id == "none":
                        continue
                    for option in self._room_attribute_options(self.hass, entity_id):
                        attrs_by_value.setdefault(option["value"], option)
                attrs = list(attrs_by_value.values())
                if value[attr_key] and value[attr_key] not in attrs_by_value and value[attr_key] == old.get(
                        attr_key.removeprefix("general_")):
                    attrs_by_value[value[attr_key]] = {"value": value[attr_key], "label": value[attr_key]}
                    attrs = list(attrs_by_value.values())
                chosen = value[attr_key] if value[attr_key] in attrs_by_value else "__state__"
                fields[field(attr_key, chosen)] = select(attrs)
        for key in ("general_occupied_radius_m", "general_arrival_radius_m"):
            fields[field(key, value[key])] = selector.NumberSelector(selector.NumberSelectorConfig(
                min=0, max=1_000_000, step=1, unit_of_measurement="m",
                mode=selector.NumberSelectorMode.BOX))
        fields[field("general_away_cooldown_minutes", value["general_away_cooldown_minutes"])] = (
            selector.NumberSelector(selector.NumberSelectorConfig(
                min=0, max=240, step=1, unit_of_measurement="min",
                mode=selector.NumberSelectorMode.BOX)))
        fields[field("general_source_freshness_mode", value["general_source_freshness_mode"])] = select([
            {"value": "auto", "label": "Automatic (by source type)"},
            {"value": "custom", "label": "Custom timeout"},
        ])
        fields[field("general_source_stale_minutes", value["general_source_stale_minutes"])] = (
            selector.NumberSelector(selector.NumberSelectorConfig(
                min=10, max=1440, step=1, unit_of_measurement="min",
                mode=selector.NumberSelectorMode.BOX)))
        fields[field("general_home_policy", value["general_home_policy"])] = select([
            {"value": "any_home", "label": "Any home"},
            {"value": "all_home", "label": "All home"},
        ])
        fields[field("global_threshold_max_age_mode", value["global_threshold_max_age_mode"])] = select([
            {"value": "auto", "label": "Automatic (by source type)"},
            {"value": "custom", "label": "Custom timeout"},
        ])
        for name in DEFAULT_THRESHOLDS:
            low = -40 if name in ("min_outdoor_temp", "max_outdoor_temp") else 1
            high = (100 if name in ("indoor_mold", "indoor_humidity")
                    else 100000 if name == "max_age_minutes" else 10000)
            key = f"global_threshold_{name}"
            fields[field(key, value[key])] = selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=low, max=high, step=1,
                    mode=selector.NumberSelectorMode.BOX))
        fields[field("pollen_high_from", value["pollen_high_from"])] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=100, step=0.1,
                mode=selector.NumberSelectorMode.BOX))
        fields[field("pollen_max_scale", value["pollen_max_scale"])] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=100, step=0.1,
                mode=selector.NumberSelectorMode.BOX))
        fields[field("pollen_avoid_ventilation", value["pollen_avoid_ventilation"])] = selector.BooleanSelector()
        fields[field(CONF_WINDOW_OPEN_TIMEOUT_MINUTES, value[CONF_WINDOW_OPEN_TIMEOUT_MINUTES])] = (
            selector.NumberSelector(selector.NumberSelectorConfig(
                min=0, max=MAX_WINDOW_OPEN_TIMEOUT_MINUTES, step=1,
                unit_of_measurement="min", mode=selector.NumberSelectorMode.BOX)))
        fields[field(CONF_WINDOW_CLOSE_COOLDOWN_MINUTES, value[CONF_WINDOW_CLOSE_COOLDOWN_MINUTES])] = (
            selector.NumberSelector(selector.NumberSelectorConfig(
                min=0, max=MAX_WINDOW_CLOSE_COOLDOWN_MINUTES, step=1,
                unit_of_measurement="min", mode=selector.NumberSelectorMode.BOX)))
        fields[field(CONF_LANGUAGE, value[CONF_LANGUAGE])] = select(
            language_choices, translation_key="output_language")
        fields[field(CONF_QUIET_HOURS_ENABLED, value[CONF_QUIET_HOURS_ENABLED])] = selector.BooleanSelector()
        for key in (CONF_QUIET_HOURS_START, CONF_QUIET_HOURS_END):
            fields[field(key, value[key])] = selector.TimeSelector()
        from .hub_delivery import hub_installed
        if hub_installed(self.hass):
            fields[field(CONF_HUB, value.get(CONF_HUB, False))] = selector.BooleanSelector()
        fields[field(CONF_SHOW_ROOM_SMILEYS, value[CONF_SHOW_ROOM_SMILEYS])] = selector.BooleanSelector()
        fields[field(CONF_USE_MOLD, value[CONF_USE_MOLD])] = selector.BooleanSelector()
        fields[field(CONF_AWAY_WINDOWS_ALERT, value[CONF_AWAY_WINDOWS_ALERT])] = selector.BooleanSelector()
        if hub_installed(self.hass):
            # Person and delivery modes are deliberately explicit, not all
            # registered users or all physical output devices.
            fields[field(CONF_AWAY_WINDOWS_PERSONS, value[CONF_AWAY_WINDOWS_PERSONS])] = (
                select(options[CONF_AWAY_WINDOWS_PERSONS], multiple=True))
            fields[field(CONF_AWAY_WINDOWS_DELIVERY, value[CONF_AWAY_WINDOWS_DELIVERY])] = (
                select(options[CONF_AWAY_WINDOWS_DELIVERY], multiple=True,
                       translation_key="away_window_delivery"))
        return self.async_show_form(step_id="setup_general", errors=errors, data_schema=probatio.Schema(fields))


# Data-entry flow step IDs are fixed methods, while each flow instance selects
# its existing room order and supplies translated name placeholders. Defining
# these methods once (not dynamically on a live flow instance) is compatible
# with Home Assistant's async_step_<next_step_id> dispatch.
def _room_slot_step(index: int):
    async def handler(self, user_input=None):
        return await self._open_room_menu_slot(index)
    handler.__name__ = f"async_step_room_{index}"
    return handler


for _room_slot in range(_ROOM_MENU_SLOTS):
    setattr(RoomSetupMixin, f"async_step_room_{_room_slot}",
            _room_slot_step(_room_slot))
