"""Room-aware occupancy and climate diagnostics, independent of actuator writes."""
from __future__ import annotations
from typing import Any
from datetime import datetime, timezone
import time
from .climate_schedule import scheduled_sleep
from .climate_hvac_modes import native_air_mode_advice
from .climate_coordination import (assigned_entities, room_equipment_plan,
                                   device_inventory, planning_capabilities)

from .climate_strategy import (capabilities,home_away_evidence,occupied_evidence,
                               policy)
from .discovery import entity_area, temperature_sensor_c, is_stale


def _bool_state(hass:Any,entity_id:str,*,max_age_minutes:float=240) -> bool|None:
    s=hass.states.get(entity_id)
    if s is None or s.state in ("unknown","unavailable","none"): return None
    if s.domain=="binary_sensor":
        if is_stale(s,max_age_minutes): return None
        return True if s.state=="on" else False if s.state=="off" else None
    if s.domain in ("person","device_tracker"):
        # HA's non-home named zones are away (work, school, etc.).
        # Only the literal state 'home' counts as home presence.
        if s.state=="home": return True
        if s.state=="not_home" or (
            isinstance(s.state,str) and s.state
            not in ("home","unknown","unavailable","none")
        ): return False
        return None
    if s.domain in ("number", "input_number", "sensor"):
        from .occupancy_policy import _bool_presence
        return _bool_presence(s, max_age_minutes)
    return None


def _presence_ids(hass:Any,area:str,config:dict) -> list[str]:
    selected=config.get("occupancy_sensors")
    if isinstance(selected,list):
        return [x for x in selected if isinstance(x,str) and x.startswith((
                    "binary_sensor.", "number.", "input_number.", "sensor."))
                and entity_area(hass,x)==area]
    # Auto-discover only real presence/occupancy device_class in HA registry.
    result=[]
    for s in hass.states.async_all("binary_sensor"):
        if (entity_area(hass,s.entity_id)==area and
            str(s.attributes.get("device_class","")).casefold() in ("occupancy","presence")):
            result.append(s.entity_id)
    return sorted(result)


def gather(hass:Any,room:Any,settings:dict,*,prior_mode:str|None=None,
           now:float|None=None,comfort_target_c:float|None=None,
           outdoor_safe:bool|None=None,duplicate_equipment:dict|None=None,
           require_window_contact:bool=False,
           global_presence:dict|None=None,
           known_areas:set[str]|None=None,
           selected_temperature_c:float|None=None,
           temperature_evidence:dict|None=None,
           selected_humidity_entities:list[str]|None=None,
           arrival_preparation:dict|None=None)->tuple[dict,set[str]]:
    """Expose what should happen, with provenance, without operating devices."""
    if not isinstance(settings,dict) or not settings.get("enabled"):
        return {"status":"disabled"},set()
    area=room.area_id
    tracker_ids=settings.get("away_entities",[])
    if not isinstance(tracker_ids,list): tracker_ids=[]
    trackers=[e for e in tracker_ids if isinstance(e,str) and e.startswith(("person.","device_tracker.","binary_sensor."))]
    from .away_override import AWAY_OVERRIDE_REASON
    shared = isinstance(global_presence,dict) and bool(global_presence)
    if shared:
        from .occupancy_policy import room_presence, home_presence
        at_home,home_reason,trackers=home_presence(hass,global_presence,trackers)
    else:
        at_home,home_reason=home_away_evidence(
            [_bool_state(hass,x) for x in trackers],
            mode=settings.get("away_policy","any_home"),
        )

    # Whole-home absence is already sufficient. Do not discover/read room
    # sources or run a room-vacancy timer while the household is verified Away.
    if at_home == "away":
        occupied,occ_reason,sensors="unoccupied","verified_home_away",[]
    elif shared:
        occupied,occ_reason,sensors=room_presence(
            hass,area,settings,global_presence,
            known_areas=known_areas or {area},home_status=at_home,
        )
        if occupied == "unoccupied" and occ_reason not in (
            "verified_room_list_unoccupied", "verified_home_away",
        ):
            # Per-room sensors require a stable vacancy interval. A fresh
            # authoritative list explicitly omitting this room is already
            # verified, so do not invent presence during a second timer.
            delay = settings.get("unoccupied_delay_minutes", 10)
            try:
                delay = float(delay)
            except (ValueError,TypeError,OverflowError):
                delay = 10.
            if not 0 <= delay <= 240:
                delay = 10.
            sources = list(sensors)
            if isinstance(global_presence.get("occupied_rooms_entity"),str):
                sources.append(global_presence["occupied_rooms_entity"])
            now_clock=time.time() if now is None else now
            for source in sources:
                state = hass.states.get(source)
                if source == global_presence.get("occupied_rooms_entity") and (
                    global_presence.get("occupied_rooms_attribute")
                ):
                    # Home Assistant updates attributes without changing the
                    # entity's state. Use the attribute update time for dwell.
                    changed = getattr(state, "last_updated", None)
                else:
                    changed = (getattr(state,"last_changed",None) or
                               getattr(state,"last_updated",None))
                if (not isinstance(changed,datetime) or changed.tzinfo is None
                        or not 0<=now_clock-changed.timestamp()
                        or now_clock-changed.timestamp()<delay*60):
                    occupied,occ_reason="unknown","awaiting_stable_unoccupied_period"
                    break
    else:
        sensors=_presence_ids(hass,area,settings)
        from .freshness_policy import configured_limit
        age_limit = configured_limit(settings, family="room_presence",
            minutes_key="occupancy_stale_minutes", mode_key="occupancy_freshness_mode")
        occupants=[_bool_state(hass,s,max_age_minutes=age_limit) for s in sensors]
        occupied,occ_reason=occupied_evidence(
            occupants,unknown_policy=settings.get("unknown_occupancy","occupied")
        )
        # No motion alone does not prove vacancy. Preserve the legacy room
        # dwell when there is no shared presence configuration.
        if occupied=="unoccupied":
            try: delay=float(settings.get("unoccupied_delay_minutes",10))
            except (ValueError,TypeError,OverflowError): delay=10
            if not 0<=delay<=240: delay=10
            if delay > 0:
                clock=time.time() if now is None else now
                for entity in sensors:
                    state=hass.states.get(entity)
                    changed=(getattr(state,"last_changed",None) or
                             getattr(state,"last_updated",None))
                    if not isinstance(changed,datetime) or changed.tzinfo is None:
                        occupied,occ_reason="occupied","off_duration_unverified"
                        break
                    seconds=clock-changed.timestamp()
                    if seconds<0 or seconds<delay*60:
                        occupied,occ_reason="occupied","awaiting_stable_unoccupied_period"
                        break
    temperature_id=settings.get("temperature_entity")
    pinned=isinstance(temperature_id,str) and bool(temperature_id)
    # A Manager-supplied temperature is already source/area/freshness
    # validated, including any explicit pin. Do not re-read and accidentally
    # accept a pinned source rejected by the selected room inventory.
    temp=(selected_temperature_c if temperature_evidence is not None
          else temperature_sensor_c(hass,temperature_id,10) if pinned
          else None)
    if temp is not None and not -60 <= temp <= 85:
        temp=None
    climate_id=settings.get("climate_entity")
    state=hass.states.get(climate_id) if isinstance(climate_id,str) and climate_id.startswith("climate.") else None
    cap=capabilities(state.attributes,state.state) if state else {"kind":"unavailable"}
    strategy=settings.get("controller","device")
    primary_cap=cap
    if strategy=="device":
        cap=planning_capabilities(cap,device_inventory(hass,area,settings))
    if strategy in ("on_off","pwm","proportional"):
        kind="number" if strategy=="proportional" else "switch"
        capability={"kind":kind,"heat":False,"cool":False,"setpoint":False}
        for key,mode in (("heat_actuator","heat"),("cool_actuator","cool")):
            entity=settings.get(key)
            if not isinstance(entity,str) or not entity.startswith(kind+"."):
                continue
            if entity_area(hass,entity)!=area:
                continue
            candidate=hass.states.get(entity)
            if candidate is None or candidate.state in ("unavailable","unknown"):
                continue
            if kind=="switch":
                capability[mode]=candidate.state in ("on","off")
            else:
                attrs=candidate.attributes
                try: valid=0<=float(candidate.state)<=100
                except (ValueError,TypeError,OverflowError): valid=False
                capability[mode]=(valid and attrs.get("unit_of_measurement")=="%"
                    and attrs.get("min")==0 and attrs.get("max")==100)
        cap=capability
    window_safe=not any(win.opened is True for win in room.windows) and (
        bool(room.windows) or not require_window_contact
    )
    window_evidence=("missing_required_contact" if not room.windows and require_window_contact
                     else "no_contact_configured" if not room.windows else
                     "open_or_unavailable_contact" if not window_safe else
                     "window_state_unknown" if any(w.opened is None for w in room.windows) else
                     "all_contacts_closed")
    time_zone=getattr(getattr(hass,"config",None),"time_zone",None) or "UTC"
    local_sleeping,local_evidence=scheduled_sleep(
        settings,time.time() if now is None else now,time_zone,
    )
    from .occupancy_policy import controlled_sleep_presence
    sleeping,sleep_evidence=controlled_sleep_presence(
        hass,area,global_presence or {},known_areas or {area},
        home_status=at_home,room_status=occupied,now=now,local_sleeping=local_sleeping,
        local_reason=local_evidence,
    )
    sleep_verified=sleeping is not None
    # The legacy diagnostic occupancy helper may conservatively report
    # "occupied" when evidence is missing/partial. That is safe for hold logic,
    # but Comfort must mean VERIFIED room presence. Feed unknown into profile
    # selection for those conservative cases, so it resolves to Home, never Away.
    profile_occupied = (
        "unknown"
        if occ_reason in ("no_sensor_conservative", "unknown_sensor_conservative",
                          "off_duration_unverified", "awaiting_stable_unoccupied_period")
        and occupied == "occupied"
        else occupied
    )
    # Simple automatic comfort uses real room RH, not assumed clothing,
    # metabolic rate, radiant temperature or fan wind speed.
    from .pid_math import finite
    comfort_rh=None
    if selected_humidity_entities is not None:
        from .room_sources import aggregate
        comfort_rh,_=aggregate(hass,selected_humidity_entities,area,"humidity",10)
    else:
        observed=[finite(getattr(item,"value",None),0.1,100)
                  for item in room.readings
                  if getattr(item,"metric",None)=="humidity"]
        observed=[value for value in observed if value is not None]
        comfort_rh=(sum(observed)/len(observed)) if observed else None
    from .room_doors import observe as observe_room_door
    co2_values = [
        finite(getattr(item, "value", None), 0, 50000)
        for item in room.readings
        if getattr(item, "metric", None) == "co2"
        and getattr(item, "available", False) is True
    ]
    co2_values = [value for value in co2_values if value is not None]
    forced_away = home_reason == AWAY_OVERRIDE_REASON
    if forced_away and arrival_preparation:
        arrival_preparation = {
            **arrival_preparation, "arrival_preparing": False,
            "arrival_preparation_expires_at": None, "room_preparation_deadline": None,
        }
    preparing_room = bool(arrival_preparation and arrival_preparation.get("room_preparation_deadline"))
    door = observe_room_door(
        hass, area, settings, occupancy=profile_occupied,
        occupancy_evidence=occ_reason,
        occupancy_sources=[source for source in sensors
                           if source != (global_presence or {}).get("occupied_rooms_entity")],
        home=at_home, sleeping=sleeping,
        temperature_c=temp, humidity_rh=comfort_rh,
        co2_ppm=max(co2_values) if co2_values else None,
        window_safe=window_safe,
        now=datetime.fromtimestamp(now, timezone.utc) if now is not None else None,
        preparing_arrival=bool(arrival_preparation and
                               arrival_preparation.get("arrival_preparing")) or preparing_room,
    )
    result=policy(settings,temp_c=temp,capability=cap,at_home="home" if preparing_room else at_home,
                  occupied="occupied" if preparing_room else profile_occupied,sleeping=sleeping,
                  door_eco_active=door["eco_active"],
                  manual_profile="away" if forced_away else settings.get("manual_profile"),
                  prior_mode=prior_mode,
                  window_safe=window_safe,comfort_target_c=comfort_target_c,
                  comfort_humidity_rh=comfort_rh,
                  preparing_arrival=bool(arrival_preparation and
                                         arrival_preparation.get("arrival_preparing")))

    temperature_intent={"status":result.state,"mode":result.desired_hvac_mode,
                        "window_safe":window_safe}
    # Prefer the exact user-selected RH source group. The older single
    # humidity_entity pin is used only where no room group was configured.
    # A fully absent group must never authorize physical humidity control.
    if selected_humidity_entities is not None:
        humidity_sources=list(dict.fromkeys(
            e for e in selected_humidity_entities if isinstance(e,str) and e
        ))
    else:
        pin=settings.get("humidity_entity")
        humidity_sources=[pin] if isinstance(pin,str) and pin else None
    equipment=room_equipment_plan(
        hass,area,settings,temperature_intent,room.readings,
        outdoor_safe=outdoor_safe,duplicates=duplicate_equipment,
        humidity_source_entities=humidity_sources,
    )
    native_air=native_air_mode_advice(
        hass,area,settings,equipment,time.time() if now is None else now,
    )

    return {
        "humidity_source_entities": humidity_sources if humidity_sources is not None else [],
        "door": door, "door_eco_active": door["eco_active"],
        **(arrival_preparation or {}),
        "automatic_comfort_input_rh": comfort_rh if settings.get("target_source")=="auto_comfort" else None,
        "humidity_management":equipment.get("humidity", {"status":"unavailable"}),
        "equipment_plan":equipment,
        "native_air_mode_advice":native_air,
        "status":result.state,
        "profile":result.profile,"mode":result.desired_hvac_mode,
        "temperature_target_c":result.temperature_c,
        "low_target_c":result.range_low_c,
        "high_target_c":result.range_high_c,
        "reason":result.reason,"controller":result.controller,
        "occupancy":occupied,"occupancy_evidence":occ_reason,
        "presence_entities":sensors,"away":at_home,"away_evidence":home_reason,
        "forced_away":forced_away,
        "absence_delay_minutes":settings.get("unoccupied_delay_minutes",10),
        "sleep_schedule_active":sleeping,"sleep_schedule_evidence":sleep_evidence,
        "sleeping":sleeping if sleep_verified else None,
        "global_presence":global_presence if isinstance(global_presence,dict) else None,
        "known_presence_areas":sorted(known_areas or {area}),
        "tracker_entities":trackers,
        "climate_entity":climate_id,"climate_capabilities":primary_cap,
        "room_planning_capabilities":cap,
        "temperature_entity":temperature_id,"temperature_c":temp,
        "temperature_evidence":temperature_evidence or {
            "status": "ready" if temp is not None else "temperature_unavailable",
            "source": "pinned_sensor" if pinned else "not_configured",
            "entity_ids": [temperature_id] if pinned else [],
        },
        "window_safe":window_safe,
        "window_evidence":window_evidence,
        "window_contacts":[win.entity_id for win in room.windows],
        "automatic_actuation_enabled": bool(
            settings.get("allow_actuation") and
            (strategy in ("device","on_off","pwm","proportional")) and
            (strategy=="device" or settings.get("direct_hardware_confirmed"))
        ),
        "note":"Only explicitly authorized same-room actuators are controllable; equipment safety remains external",
    },(set(sensors+trackers+door["sensor_entities"]+[x for x in (temperature_id,climate_id)
                           if isinstance(x,str)]) | assigned_entities(settings) |
          ({settings["humidity_entity"]} if isinstance(settings.get("humidity_entity"),str) else set()))
