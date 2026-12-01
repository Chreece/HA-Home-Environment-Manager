"""Home Environment Manager."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import probatio

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN, PLATFORMS, LANGUAGES
from .manager import AirQualityManager
from .lifecycle import is_running, is_stopping, create_background_task

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Serve the canonical integration."""
    hass.data.setdefault(DOMAIN, {})
    frontend = Path(__file__).parent / "frontend"
    loader = "home-environment-manager-loader.js"
    await hass.http.async_register_static_paths([
        StaticPathConfig(f"/{DOMAIN}/{name}", str(frontend / name), True)
        for name in (loader, "home-environment-manager-card.js")
    ])
    # The loader passes this release's cache key to the card on every attempt.
    manifest = await hass.async_add_executor_job(
        lambda: json.loads(
            (Path(__file__).parent / "manifest.json").read_text(encoding="utf-8")
        )
    )
    from .entry_cleanup import remember_frontend_resource

    url = f"/{DOMAIN}/{loader}?v={manifest['version']}"
    add_extra_js_url(hass, url)
    remember_frontend_resource(hass, url)
    # A full multi-room dashboard cannot safely fit in Recorder attributes.
    # Its authenticated WebSocket API is read-only and registered just once
    # per canonical integration setup, not once per config entry.
    from .dashboard_api import async_register_dashboard_api

    async_register_dashboard_api(hass)
    return True


NATIVE_CLIMATE_SCHEMA = probatio.Schema({
    probatio.Required("area"): cv.string,
    probatio.Required("action"): probatio.In(["pause", "resume"]),
})

CLIMATE_DIAGNOSTICS_SCHEMA = probatio.Schema({
    probatio.Optional("area"): cv.string,
})

PID_CONTROL_SCHEMA = probatio.Schema({
    probatio.Required("area"): cv.string,
    probatio.Required("action"): probatio.In(["pause", "resume", "reset"]),
})


SERVICE_SCHEMA = probatio.Schema({
    probatio.Optional("language"): probatio.In([tag for tag in LANGUAGES if tag != "auto"]),
    probatio.Optional("channels", default="both"): probatio.In(["both", "tts", "notification"]),
    probatio.Optional("areas"): probatio.All(probatio.EnsureList(), [cv.string]),
})


def _exact_room_manager(hass: HomeAssistant, area: str,
                        section: str) -> tuple[Any | None, str | None]:
    """Select exactly one active owner for room-scoped control actions.

    Multiple config entries must never silently route
    a room to the first one or broadcast a control action to multiple
    managers; ambiguous area ownership must fail closed.
    """
    candidates=[]
    for manager in hass.data.get(DOMAIN, {}).values():
        entry=getattr(manager,"entry",None)
        if entry is None:
            continue
        data=getattr(entry,"data",{})
        options=getattr(entry,"options",{})
        if not isinstance(data,dict) or not isinstance(options,dict):
            continue
        room_settings={**data,**options}.get(section,{})
        if not isinstance(room_settings,dict):
            continue
        config=room_settings.get(area)
        if isinstance(config,dict) and config.get("enabled") is True:
            candidates.append(manager)
    if len(candidates)>1:
        return None,"ambiguous_room_across_config_entries"
    if not candidates:
        return None,"room_not_configured_or_disabled"
    return candidates[0],None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    previous = getattr(entry, "runtime_data", None)
    if (getattr(previous, "_stopping", False)
            and not await previous.async_stop(shutdown=is_stopping(hass))):
        # Failed setup can be retried without async_unload_entry. Keep its
        # cleanup barrier so an unfinished writer cannot race a new manager.
        from homeassistant.exceptions import ConfigEntryNotReady
        raise ConfigEntryNotReady(
            "Previous HEM cleanup did not finish; restart Home Assistant "
            "before setting up HEM again"
        )
    from .entry_cleanup import prepare_entry_setup

    prepare_entry_setup(hass, entry)
    from .removed_sources import async_cleanup_deleted_sources
    from .advanced_comfort import async_migrate_advanced_comfort
    from .room_hubs import async_sync_room_hubs, async_watch_room_hubs, home_subentry_id
    manager = AirQualityManager(hass, entry)
    entry.runtime_data = manager
    # Even if an experimental device controller fails during its startup,
    # attempt to stop any earlier-started controllers. Leave the original
    # installation error visible and never register partial service routes.
    try:
        manager.async_register_lifecycle()
        if is_stopping(hass):
            raise asyncio.CancelledError("Home Assistant is stopping")
        # Cleanup is a Store writer too. Own it before the first blocking
        # await so HA STOP can revoke and drain it just like other restores.
        cleanup_task = asyncio.create_task(
            async_cleanup_deleted_sources(hass, entry),
            name=f"HEM deleted source cleanup {entry.entry_id}",
        )
        manager._startup_tasks.add(cleanup_task)
        try:
            await cleanup_task
        finally:
            if cleanup_task.done():
                manager._startup_tasks.discard(cleanup_task)
        if manager._stopping or is_stopping(hass):
            raise asyncio.CancelledError("Home Assistant stopped during HEM source cleanup")
        async_migrate_advanced_comfort(hass, entry)
        manager._room_subentries = async_sync_room_hubs(hass, entry)
        manager._home_subentry = home_subentry_id(entry)
        from .device_hierarchy import async_register_hierarchy
        async_register_hierarchy(hass, entry)
        await manager.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        if manager._stopping or is_stopping(hass):
            raise asyncio.CancelledError("Home Assistant stopped during HEM setup")
    except BaseException:
        from .entry_cleanup import capture_entry_runtime

        cleanup = capture_entry_runtime(hass, entry)
        cleanup.stopped = await manager.async_stop(shutdown=is_stopping(hass))
        raise
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = manager
    entry.async_on_unload(async_watch_room_hubs(hass, entry))

    # Mobile Companion actionable buttons return a unique, unguessable
    # per-proposal action token. The event can only reach the exact pending
    # owned device; native hardware and current gains are checked again by
    # the same guarded approval path as the HA button entities.
    from .pid_review import decode_mobile_action, is_pending
    from . import equipment_model as equipment_model

    # HA's event bus calls @callback handlers on the event loop. Without it,
    # the synchronous function can run in the executor and cannot safely
    # create an owned background task for a guarded pending PID approval.
    @callback
    def _pid_mobile_review_action(event):
        if manager._stopping or not is_running(hass):
            return
        decision = decode_mobile_action(event.data.get("action"))
        if decision is None:
            return
        action, token = decision
        for spec in equipment_model.specs(manager):
            review = manager.equipment.records.get(
                spec.identifier, {}
            ).get("pid_passive_review")
            if is_pending(review) and review.get("id") == token:
                task = create_background_task(
                    hass, entry,
                    manager.equipment.async_review_pid(spec, action, token=token),
                    f"{DOMAIN} mobile PID review {entry.entry_id}",
                )
                manager._tasks.add(task)
                task.add_done_callback(manager._tasks.discard)
                return

    entry.async_on_unload(hass.bus.async_listen(
        "mobile_app_notification_action", _pid_mobile_review_action
    ))

    if not hass.services.has_service(DOMAIN, "announce"):
        async def async_announce_action(call: ServiceCall) -> ServiceResponse:
            managers = list(hass.data.get(DOMAIN, {}).values())
            if not managers:
                return {"submitted": 0, "reason": "Integration is not loaded"}
            requested=call.data.get("areas")
            if requested is not None and not isinstance(requested,(list,tuple)):
                return {"submitted":0,"reason":"invalid_room_filter"}
            # An announcement belongs to an actual pending recommendation,
            # not an arbitrary config entry. The Hub alone routes speakers,
            # visual outputs, occupancy and fallback after submission.
            claims={}
            for manager in managers:
                plan=getattr(manager,"plan",None)
                for recommendation in (
                    *getattr(plan,"recommendations",()),
                    *getattr(plan,"climate_recommendations",()),
                ):
                    area=getattr(recommendation,"area_id",None)
                    if not isinstance(area,str):
                        continue
                    claims.setdefault(area,[]).append(manager)
            if requested is None:
                selected=sorted(claims)
            else:
                selected=list(dict.fromkeys(requested))
            conflicts=[area for area in selected
                       if len(set(claims.get(area,())))>1]
            if conflicts:
                # Fail the WHOLE request before any output is routed, rather
                # than partly announcing and then discovering ambiguity.
                return {"submitted":0,"reason":"ambiguous_room_across_config_entries",
                        "areas":conflicts}
            grouped={}
            for area in selected:
                owners=claims.get(area,())
                if len(owners)==1:
                    grouped.setdefault(owners[0],[]).append(area)
            if not grouped:
                return {"submitted":0,"reason":"No actionable window recommendations"}
            total=0
            errors=[]
            for manager,area_ids in grouped.items():
                outcome=await manager.async_announce(
                    language=call.data.get("language"),
                    channels=call.data.get("channels","both"),
                    areas=area_ids,
                )
                if isinstance(outcome,dict):
                    total+=int(outcome.get("submitted",0))
                    errors.extend(outcome.get("errors",[]) or [])
            result={"submitted":total}
            if errors:
                result["errors"]=errors
            return result if call.return_response else None

        hass.services.async_register(
            DOMAIN, "announce", async_announce_action,
            schema=SERVICE_SCHEMA, supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, "pid_control"):
        async def async_pid_action(call: ServiceCall) -> ServiceResponse:
            manager,why=_exact_room_manager(
                hass,call.data["area"],"pid_rooms",
            )
            if manager is None:
                return {"accepted":False,"reason":why}
            # Exact area owner: never choose the first manager implicitly.
            result = await manager.async_pid_control(
                area=call.data["area"], action=call.data["action"],
            )
            return result if call.return_response else None

        hass.services.async_register(
            DOMAIN, "pid_control", async_pid_action,
            schema=PID_CONTROL_SCHEMA, supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, "climate_control"):
        async def async_native_action(call: ServiceCall) -> ServiceResponse:
            manager,why=_exact_room_manager(
                hass,call.data["area"],"climate_rooms",
            )
            if manager is None:
                return {"accepted":False,"reason":why}
            result=await manager.async_climate_control(
                call.data["area"],call.data["action"]
            )
            return result if call.return_response else None
        hass.services.async_register(
            DOMAIN, "climate_control", async_native_action,
            schema=NATIVE_CLIMATE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, "climate_diagnostics"):
        async def async_diagnostics(call: ServiceCall) -> ServiceResponse:
            # This is an explicit read-only request. Only configured rooms
            # are reported; no raw registry secrets, device identifiers, or
            # HA service commands are collected or executed.
            managers = list(hass.data.get(DOMAIN, {}).values())
            if not managers:
                return {"schema_version": 1, "status": "not_loaded",
                        "read_only": True, "no_commands_sent": True, "rooms": []}
            area = call.data.get("area")
            responses = [manager.climate_diagnostics(area=area)
                         for manager in managers]
            rooms = [room for response in responses
                     for room in response.get("rooms", [])]
            response = {
                "schema_version": 1,
                "status": "ok" if rooms or area is None else "area_not_configured",
                "read_only": True,
                "no_commands_sent": True,
                "physical_hardware_safety_verified": False,
                "rooms": rooms,
            }
            return response if call.return_response else None

        hass.services.async_register(
            DOMAIN, "climate_diagnostics", async_diagnostics,
            schema=CLIMATE_DIAGNOSTICS_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .entry_cleanup import capture_entry_runtime

    cleanup = capture_entry_runtime(hass, entry)
    if not await entry.runtime_data.async_stop():
        return False
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    cleanup.stopped = True
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if not hass.data.get(DOMAIN):
        if hass.services.has_service(DOMAIN, "announce"):
            hass.services.async_remove(DOMAIN, "announce")
        if hass.services.has_service(DOMAIN, "pid_control"):
            hass.services.async_remove(DOMAIN, "pid_control")
        if hass.services.has_service(DOMAIN, "climate_control"):
            hass.services.async_remove(DOMAIN, "climate_control")
        if hass.services.has_service(DOMAIN, "climate_diagnostics"):
            hass.services.async_remove(DOMAIN, "climate_diagnostics")
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Permanently remove this entry's own files after normal unload."""
    from .entry_cleanup import async_remove_owned_data

    await async_remove_owned_data(hass, entry)
