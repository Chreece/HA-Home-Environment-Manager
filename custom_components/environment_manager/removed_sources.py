"""Retire permanently removed HA sources, never temporarily unavailable ones.

Registry removals are coalesced into a normal entry reload. Cleanup runs before
new controller writers start, after the previous manager has fully stopped.
A saved registry identity (not a friendly name or state timestamp) also
detects removals made while the integration was unloaded.
"""
from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any

from .config_data import mutable_copy
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
REMOVALS = f"{DOMAIN}_permanent_source_removals"
_ENTITY = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")


def references(value: Any):
    """Yield exact string keys/values, not substring matches or human names."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield from references(key)
            yield from references(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from references(item)
    elif isinstance(value, str):
        yield value


def contains(value: Any, retired: set[str]) -> bool:
    return any(item in retired for item in references(value))


def scrub(value: Any, retired: set[str]) -> Any:
    """Remove exact references from settings, preserving explicit empty lists."""
    if isinstance(value, Mapping):
        return {key: scrub(item, retired) for key, item in value.items()
                if not (isinstance(key, str) and key in retired)
                and not (isinstance(item, str) and item in retired)}
    if isinstance(value, (list, tuple)):
        result = [scrub(item, retired) for item in value
                  if not (isinstance(item, str) and item in retired)]
        return tuple(result) if isinstance(value, tuple) else result
    return value


def scrub_config(raw: Mapping, entities: set[str], controllers: set[str]) -> dict:
    data = mutable_copy(raw)
    # A controller authorization is indivisible: removing one endpoint from
    # its identity tuple must not manufacture consent for different hardware.
    settings = data.get("equipment_controllers")
    if isinstance(settings, dict):
        data["equipment_controllers"] = {
            key: value for key, value in settings.items()
            if key not in controllers and not (
                isinstance(value, Mapping) and contains(value.get("_native_authorization", {}), entities)
            )
        }
    return scrub(data, entities | controllers)


def scrub_history(raw: dict, entities: set[str], controllers: set[str], *,
                  replaced: set[str] | None = None) -> dict:
    """Remove source-attributed trends, never rewrite unrelated room samples."""
    history = mutable_copy(raw)
    # A reused entity_id may refer to a NEW physical controller. Its
    # distinct controller identity keeps its own trend, while source-only
    # historical aggregates cannot distinguish the two and are reset.
    measurements = entities | (replaced or set())
    control = history.get("controllers")
    if isinstance(control, dict) and isinstance(control.get("controllers"), list):
        kept = []
        for record in control["controllers"]:
            if not isinstance(record, dict):
                continue
            if (record.get("controller_id") in controllers
                    or contains(record.get("source_entity_ids", []), entities)):
                continue
            series = record.get("series")
            if isinstance(series, list):
                record["series"] = [row for row in series if not contains(
                    {key: row.get(key) for key in
                     ("source_entity_ids", "selected_feedback_source_ids")}, entities
                )] if all(isinstance(row, dict) for row in series) else []
            if record.get("series"):
                kept.append(record)
        control["controllers"] = kept
    for area, metrics in list(history.get("averages", {}).items()):
        if not isinstance(metrics, dict):
            continue
        for metric, series in list(metrics.items()):
            if not isinstance(series, dict):
                continue
            rows = [{key: value for key, value in series.items() if key != "previous"},
                    *series.get("previous", [])]
            valid = [row for row in rows if isinstance(row, dict)
                     and not contains(row.get("sources", []), measurements)]
            if len(valid) == len(rows):
                continue
            if valid:
                metrics[metric] = {**valid[0], "previous": valid[1:], "gap": True}
            else:
                metrics.pop(metric, None)
        if not metrics:
            history["averages"].pop(area, None)
    if isinstance(history.get("daily"), dict):
        history["daily"] = {key: value for key, value in history["daily"].items()
                            if key.partition("|")[2] not in measurements}
    for points in history.get("areas", {}).values():
        if isinstance(points, list):
            for point in points:
                if isinstance(point, dict) and point.get("radon_source") in measurements:
                    for key in tuple(point):
                        if key.startswith("radon"):
                            point.pop(key)
    return history


def scrub_records(raw: Any, retired: set[str]) -> Any:
    """Drop exact device records, not arbitrary unrelated safety journals."""
    if isinstance(raw, dict):
        if any(isinstance(raw.get(key), str) and raw[key] in retired for key in
               ("entity", "entity_id", "source_entity_id", "source_device_id",
                "controller_id", "primary", "cover")):
            return None
        result = {}
        for key, value in raw.items():
            if isinstance(key, str) and key in retired:
                continue
            if isinstance(value, str) and value in retired:
                continue
            cleaned = scrub_records(value, retired)
            if cleaned is not None or value is None:
                result[key] = cleaned
        return result
    if isinstance(raw, (list, tuple)):
        return [cleaned for item in raw
                if not (isinstance(item, str) and item in retired)
                and ((cleaned := scrub_records(item, retired)) is not None
                     or item is None)]
    return raw


def capture_removal(manager: Any, event: Any) -> None:
    """Only HA registry *remove* events may authorize permanent deletion."""
    data = event.data
    if data.get("action") != "remove":
        return
    entity = data.get("entity_id")
    # Entity removal is not removal of its parent physical device (e.g. a
    # diagnostic endpoint can disappear while the appliance still exists).
    physical = None if isinstance(entity, str) else data.get("device_id")
    keys = {value for value in (entity, physical) if isinstance(value, str)}
    if not keys:
        return
    records = getattr(manager.equipment, "records", {})
    history = getattr(manager, "_environment_history", None)
    specs = getattr(manager, "_device_hierarchy", {}).get("controllers", {})
    related = {identifier for identifier, item in specs.items()
               if ((entity and entity in item["spec"].source_entities)
                   or (physical and item["spec"].source_device_id == physical))}
    if not (related or contains(manager.settings, keys) or contains(records, keys)
            or (history is not None and contains(history.snapshot(), keys))):
        return
    bucket = manager.hass.data.setdefault(REMOVALS, {}).setdefault(
        manager.entry.entry_id, {"entities": set(), "devices": set(), "controllers": set()})
    if isinstance(entity, str):
        bucket["entities"].add(entity)
    if isinstance(physical, str) and not isinstance(entity, str):
        bucket["devices"].add(physical)
    bucket["controllers"].update(related)


def pending_removal(manager: Any) -> bool:
    return bool(manager.hass.data.get(REMOVALS, {}).get(manager.entry.entry_id))


async def async_cleanup_deleted_sources(hass: Any, entry: Any) -> None:
    """Prune owned settings/journals before the new entry starts any writer."""
    try:
        from homeassistant.helpers import device_registry as dr, entity_registry as er
        from homeassistant.helpers.storage import Store
    except ImportError:
        return
    from .entry_cleanup import STORE_NAMES, _notice_ids, entry_store
    registry, devices = er.async_get(hass), dr.async_get(hass)
    entry_id = entry.entry_id

    def owned_devices():
        # HA 2026.10 exposes an iterable collection, not a mapping. Prefer
        # its entry-scoped index rather than scanning all native devices.
        for_entry = getattr(dr, "async_entries_for_config_entry", None)
        if callable(for_entry):
            main = tuple(for_entry(devices, entry_id))
            children_for_entry = getattr(dr, "async_child_entries_for_config_entry", None)
            return (*main, *(children_for_entry(devices, entry_id)
                             if callable(children_for_entry) else ()))
        collection = devices.devices
        return tuple(collection.values() if isinstance(collection, Mapping) else collection)

    def owned_by_entry(device):
        owner = getattr(device, "config_entry_id", None)
        return owner == entry_id if isinstance(owner, str) else (
            set(getattr(device, "config_entries", ())) == {entry_id})
    pending = hass.data.get(REMOVALS, {}).get(entry_id, {})
    registered = {item.entity_id: item for item in registry.entities.values()}
    identities = {getattr(item, "id", None) for item in registered.values()}
    entities = {eid for eid in pending.get("entities", ()) if eid not in registered}
    deleted_devices = {did for did in pending.get("devices", ())
                       if devices.async_get(did) is None}
    retired = set(pending.get("controllers", ()))
    retired_physical = {}
    old_sources = set(entities)

    def store(name):
        return entry_store(hass, entry_id, name)

    provenance_store = Store(hass, 1, f"{DOMAIN}.source_registry_{entry_id}")
    prior = await provenance_store.async_load()
    prior = prior if isinstance(prior, dict) else {}
    for eid, identity in prior.items():
        if isinstance(identity, str) and identity not in identities:
            old_sources.add(eid)
            if eid not in registered:
                entities.add(eid)

    equipment_store = store("equipment")
    equipment = await equipment_store.async_load()
    records = equipment.get("records", {}) if isinstance(equipment, dict) else {}
    if isinstance(records, dict):
        for identifier, record in records.items():
            if not isinstance(record, dict):
                continue
            physical = record.get("source_device_id")
            sources = set(record.get("sources", ()))
            # An old device ID absent from the *registry* proves deletion,
            # even if a replacement now owns the exact same entity_id.
            gone = isinstance(physical, str) and devices.async_get(physical) is None
            if gone or sources.intersection(entities) or identifier in retired:
                retired.add(identifier)
                retired_physical[identifier] = physical
                if gone:
                    deleted_devices.add(physical)
                    old_sources.update(sources)
                    entities.update(eid for eid in sources if eid not in registered)

    # A registry removal can affect a former controller even if its equipment
    # journal had already been cleared. Its owned configuration URL identifies
    # the exact native physical device, not another similarly named device.
    for device in owned_devices():
        if not owned_by_entry(device):
            continue
        url = str(getattr(device, "configuration_url", "") or "")
        if not url.startswith("homeassistant://config/devices/device/"):
            continue
        native = url.rsplit("/", 1)[-1]
        if devices.async_get(native) is not None:
            continue
        for domain, identifier in getattr(device, "identifiers", ()):
            if domain == DOMAIN and identifier.startswith(entry_id + "_"):
                retired.add(identifier)
                retired_physical[identifier] = native
                deleted_devices.add(native)

    if entities or retired or deleted_devices or old_sources:
        before = {**entry.data, **entry.options}
        old_occupancy = before.get("occupancy_global", {})
        data = scrub_config(entry.data, entities | deleted_devices, retired)
        options = scrub_config(entry.options, entities | deleted_devices, retired)
        # Reused entity names do not inherit an old per-device legacy profile.
        for cfg in (data, options):
            rooms = cfg.get("climate_rooms", {})
            if isinstance(rooms, dict):
                for room in rooms.values():
                    if isinstance(room, dict) and isinstance(room.get("device_settings"), dict):
                        for source in old_sources:
                            room["device_settings"].pop(source, None)
        after = {**data, **options}
        if data != entry.data or options != entry.options:
            hass.config_entries.async_update_entry(entry, data=data, options=options)

        # Do not lose other controllers' acknowledged output ownership. A
        # removed auxiliary dependency revokes its intent and pauses that
        # controller rather than pretending its remaining appliance is OFF.
        if isinstance(equipment, dict) and isinstance(records, dict):
            clean_records = {}
            for identifier, record in records.items():
                if identifier in retired:
                    continue
                if isinstance(record, dict) and contains(record, entities | deleted_devices):
                    record = scrub_records(record, entities | deleted_devices)
                    if record is None:
                        continue
                    record["paused"] = "source_removed_requires_reconciliation"
                    for key in ("baseline", "power", "off_at"):
                        record.setdefault(key, {})
                clean_records[identifier] = record
            changed = {**equipment, "records": clean_records}
            if changed != equipment:
                await equipment_store.async_save(changed)

        history_store = store("environment_history")
        history = await history_store.async_load()
        if isinstance(history, dict):
            changed = scrub_history(history, entities, retired, replaced=old_sources - entities)
            if changed != history:
                await history_store.async_save(changed)

        # Retain only a job-ID cancellation tombstone if the Hub may still
        # own an old warning. The retired device's metadata is erased now.
        fault_store = store("device_faults")
        fault_data = await fault_store.async_load()
        if isinstance(fault_data, dict):
            retired_keys = entities | old_sources | deleted_devices | retired
            cleaned_faults = {
                "offline_notified": [key for key in fault_data.get("offline_notified", [])
                                     if key not in retired_keys],
                "native_notified": {key: value for key, value in
                                    fault_data.get("native_notified", {}).items()
                                    if key not in retired_keys},
                "queued_jobs": {key: ({"kind": "retired"} if contains(value, retired_keys)
                                     else value)
                                for key, value in fault_data.get("queued_jobs", {}).items()},
            }
            if cleaned_faults != fault_data:
                await fault_store.async_save(cleaned_faults)

        occupancy_changed = old_occupancy != after.get("occupancy_global", {})
        for name in STORE_NAMES:
            if name in ("equipment", "environment_history", "source_registry", "device_faults"):
                continue
            owned = store(name)
            if occupancy_changed and name in ("presence_absence", "arrival_preparation"):
                await owned.async_remove()
                continue
            raw = await owned.async_load()
            if not isinstance(raw, dict):
                continue
            clean = scrub_records(raw, entities | deleted_devices | retired)
            if isinstance(clean, dict) and clean != raw:
                await owned.async_save(clean)

        # Retire HEM-created child entities only; never remove a native HA
        # device/entity or another integration's Recorder history.
        from .device_hierarchy import managed_devices, managed_shade_devices
        live = {spec.identifier for spec in (
            *managed_devices(hass, entry_id, after),
            *managed_shade_devices(hass, entry_id, after),
        )}
        generated = set()
        for device in owned_devices():
            ids = {identifier for domain, identifier in device.identifiers
                   if domain == DOMAIN and identifier in retired and identifier not in live}
            if not ids or not owned_by_entry(device):
                continue
            for item in tuple(registry.entities.values()):
                if (item.device_id == device.id and item.platform == DOMAIN
                        and item.config_entry_id == entry_id):
                    generated.add(item.entity_id)
                    registry.async_remove(item.entity_id)
            # Refuse to delete a device shared with another config entry.
            if owned_by_entry(device):
                devices.async_remove_device(device.id)
        for item in tuple(registry.entities.values()):
            if (item.platform == DOMAIN and item.config_entry_id == entry_id
                    and any(item.unique_id.startswith(identifier + "_")
                            for identifier in retired if "_channel_" in identifier)):
                generated.add(item.entity_id)
                registry.async_remove(item.entity_id)
        if generated and hass.services.has_service("recorder", "purge_entities"):
            try:
                await hass.services.async_call("recorder", "purge_entities",
                                               {"entity_id": sorted(generated)}, blocking=True)
            except Exception:
                _LOGGER.warning("Unable to purge retired HEM entity Recorder history", exc_info=True)
        if hass.services.has_service("persistent_notification", "dismiss"):
            for identifier in retired:
                for notice in _notice_ids(entry_id, identifier, retired_physical.get(identifier)):
                    await hass.services.async_call("persistent_notification", "dismiss",
                                                   {"notification_id": notice}, blocking=True)
        _LOGGER.info("HEM permanently removed %s deleted source(s) and %s retired controller(s)",
                     len(entities), len(retired))

    # Keep identity provenance even for previously deselected sources so
    # their attributed history can be removed after a subsequent HA deletion.
    current_config = {**entry.data, **entry.options}
    new = {eid: identity for eid, identity in prior.items()
           if identity in identities}
    for eid in set(references(current_config)):
        if not _ENTITY.fullmatch(eid):
            continue
        item = registered.get(eid)
        identity = getattr(item, "id", None)
        if isinstance(identity, str) and getattr(item, "platform", None) != DOMAIN:
            new[eid] = identity
    if new != prior:
        await provenance_store.async_save(new)
    hass.data.get(REMOVALS, {}).pop(entry_id, None)
