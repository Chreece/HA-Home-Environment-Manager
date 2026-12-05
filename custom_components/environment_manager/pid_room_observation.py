"""Read-only adaptive PID comparisons for verified room boundary conditions.

This ledger is deliberately separate from the adaptive apply/review pipeline.
It stores only bounded assessment summaries, never live buffers or gain proposals.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite

from .pid_adaptive import AdaptiveObserver
from .pid_room_text import FIELDS

CONDITIONS = ("closed", "interior_open")
MAX_CONTEXTS = 12
HISTORY_SECONDS = 7 * 86400
MIN_SETTLING_SECONDS = 120
STORE_KEY = "pid_room_observation"


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def boundary(hass, area, room, settings, plan, now, sample_seconds):
    """Use only the room's enrolled contacts, independent of actuator policy."""
    from homeassistant.helpers import entity_registry as er

    from .discovery import entity_area, is_window_contact
    from .room_doors import contact_observation
    from .room_sources import native, selected
    from .window_contact import opened

    windows = selected(settings, area, "windows")
    if windows is None:
        # Legacy rooms may have a resolved inventory rather than an explicit list.
        own_room = next((item for item in (*getattr(plan, "rooms", ()),
                                          *getattr(plan, "climate_rooms", ()))
                         if getattr(item, "area_id", None) == area), None)
        windows = tuple(item.entity_id for item in own_room.windows) if own_room else ()
    doors = room.get("door_sensors", ())
    doors = doors if isinstance(doors, (list, tuple)) else ()
    registry = er.async_get(hass)
    sources, positions = {}, {}
    missing = False
    exterior_open = False
    for entity in windows:
        if not isinstance(entity, str):
            missing = True
            continue
        entry = registry.async_get(entity)
        state = hass.states.get(entity)
        sources[entity] = ("window", getattr(entry, "id", None))
        reading = opened(state)
        if (reading is None or entry is None or entity_area(hass, entity) != area
                or not native(hass, entity)
                or not is_window_contact(hass, state, explicitly_selected=True)):
            missing = True
            continue
        try:
            changed = state.last_changed.timestamp() if state.last_changed.tzinfo else None
        except (AttributeError, ValueError, OverflowError, OSError):
            changed = None
        if not _number(changed) or not 0 <= changed <= now:
            missing = True
            continue
        positions[entity] = (reading, changed)
        exterior_open |= reading

    timestamp = datetime.fromtimestamp(now, timezone.utc)
    for entity in doors:
        if not isinstance(entity, str):
            missing = True
            continue
        reading = contact_observation(hass, area, entity, room, timestamp)
        entry = registry.async_get(entity)
        kind = reading["kind"]
        # A contact enrolled in both inventories is not proof of an interior
        # opening. Keep the more restrictive classification for such inputs.
        existing = sources.get(entity)
        kind = existing[0] if existing else kind
        sources[entity] = (kind, getattr(entry, "id", None))
        changed = reading.get("state_changed_epoch")
        if (entry is None or reading["health"] != "ok"
                or not _number(changed) or not 0 <= changed <= now):
            missing = True
            continue
        is_open = reading["state"] == "open"
        positions[entity] = (is_open, changed)
        exterior_open |= is_open and kind != "interior"

    inventory = tuple(sorted((entity, kind, rid) for entity, (kind, rid) in sources.items()))
    if exterior_open:
        return ("exterior_open", inventory, (), None)
    if not any(kind == "interior" for _, kind, _ in inventory) or not any(
            kind in ("window", "exterior") for _, kind, _ in inventory):
        return ("contacts_required", inventory, (), None)
    if missing or any(not rid for _, _, rid in inventory):
        return ("contact_unknown", inventory, (), None)
    settled_at = max(changed for _, changed in positions.values()) + max(
        MIN_SETTLING_SECONDS, sample_seconds if _number(sample_seconds) else 0,
    )
    if now < settled_at:
        return ("settling", inventory, (), settled_at)
    condition = "interior_open" if any(is_open for is_open, _ in positions.values()) else "closed"
    # Include the exact opening pattern AND each last-changed timestamp so
    # closing/reopening a contact between two ticks cannot join the segments.
    return (condition, inventory, tuple(sorted(positions.items())), settled_at)


def enabled_conditions(cfg):
    """Both observations are on by default only when adaptive learning runs."""
    return tuple(condition for condition, field in zip(CONDITIONS, FIELDS)
                 if cfg.get(field, True) is True)


def comparison_key(sample, condition):
    return sha256(json.dumps(
        [sample["context"], sample["gains"], condition[1]],
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


def _summary(assessment):
    performance = assessment.get("performance") or {}
    return {
        "samples": assessment["samples"],
        "observed_seconds": assessment["observed_seconds"],
        "mean_absolute_error": performance.get("mean_absolute_error"),
        "within_band_fraction": performance.get("within_band_fraction"),
        "status": assessment["status"],
        "reason": assessment["reason"],
        "assessed_at": assessment["evidence_at"],
    }


def _bank(record, now):
    bank = record.get(STORE_KEY)
    clean = {}
    if isinstance(bank, dict):
        for key, comparisons in list(bank.items())[:MAX_CONTEXTS]:
            if not isinstance(comparisons, dict):
                continue
            views = {}
            for condition in CONDITIONS:
                row = comparisons.get(condition)
                if (isinstance(row, dict) and _number(row.get("assessed_at"))
                        and 0 <= now - row["assessed_at"] <= HISTORY_SECONDS):
                    # Only short scalar summaries can pass this boundary.
                    views[condition] = {field: row.get(field) for field in (
                        "samples", "observed_seconds", "mean_absolute_error",
                        "within_band_fraction", "status", "reason", "assessed_at",
                    ) if _number(row.get(field)) or isinstance(row.get(field), str)
                    and len(row[field]) <= 64}
            if views:
                clean[key] = views
    return clean


class RoomResponseComparison:
    """One live segment; compact summaries for both conditions by exact context."""

    def __init__(self):
        self.identity = None
        self.observer = None

    def interrupt(self):
        self.identity = self.observer = None

    def prepare(self, sample, evidence, *, stepper, transfer):
        condition, _, continuity, settled_at = evidence
        if (condition not in CONDITIONS or sample.get("safe") is not True
                or sample.get("output_verified") is not True
                or "other_controller_active" in (sample.get("constraints") or ())):
            self.interrupt()
            return None
        contributors = sample["feedback"].get("contributor_ids", ())
        reports = sample["feedback"].get("source_reported_at", {})
        if (not contributors or not isinstance(reports, dict)
                or not all(_number(reports.get(entity)) and reports[entity] >= settled_at
                           for entity in contributors)):
            self.interrupt()
            return None
        key = comparison_key(sample, evidence)
        identity = (key, condition, continuity)
        observer = deepcopy(self.observer) if self.identity == identity else AdaptiveObserver(
            stepper=stepper, transfer=transfer,
        )
        return identity, observer, {**sample, "context": f"room:{key}:{condition}"}

    def record_output(self, sample, evidence):
        if self.observer is None:
            return
        if (sample is None or evidence[0] not in CONDITIONS
                or self.identity != (comparison_key(sample, evidence), evidence[0], evidence[2])
                or sample.get("output_verified") is not True
                or "other_controller_active" in (sample.get("constraints") or ())):
            self.interrupt()
            return
        self.observer.observe_output(sample.get("output_at"), sample.get("observed_output"))

    def finish(self, job, assessed, record, now):
        identity, observer, _ = job
        self.identity, self.observer = identity, observer
        if not assessed:
            return False
        key, condition, _ = identity
        view = _summary(observer.snapshot())
        if not _number(view["assessed_at"]):
            return False
        bank = _bank(record, now)
        bank.setdefault(key, {})[condition] = view
        keys = sorted(bank, key=lambda item: max(
            x["assessed_at"] for x in bank[item].values()), reverse=True)
        record[STORE_KEY] = {item: bank[item] for item in keys[:MAX_CONTEXTS]}
        return True

    def snapshot(self, sample, evidence, record, now, enabled=CONDITIONS):
        condition, _, continuity, _ = evidence
        key = comparison_key(sample, evidence)
        profiles = _bank(record, now).get(key, {})
        if self.identity == (key, condition, continuity) and self.observer is not None:
            current = _summary(self.observer.snapshot())
            if current["samples"] or condition not in profiles:
                profiles[condition] = {**current, "live": True}
        if not enabled or condition in CONDITIONS and condition not in enabled:
            condition = "disabled"
        return {"condition": condition, "profiles": profiles, "enabled": list(enabled),
                "observation_only": True}
