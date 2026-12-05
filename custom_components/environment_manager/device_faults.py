"""Read the physical device's OWN Home Assistant fault entities and attributes.

No duplicate error sensor is created. This observer links existing native
sensor/binary_sensor fault entities by exact HA device-registry ownership,
watches native source attributes, and exposes a small display snapshot through
the per-managed-device 'Announce errors' SWITCH. It never controls hardware.

Fault announcements are ON by default per device, but no existing/startup
fault is replayed as a new event. Unknown/unavailable input is NOT healthy.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping
from copy import deepcopy
import hashlib
import logging
import math
import re
from time import monotonic
from typing import Any

from .const import (
    DOMAIN, CONF_HUB, CONF_NOTIFY_TARGETS, CONF_TTS_ENGINE,
    CONF_MEDIA_PLAYERS, CONF_AUTO_TTS,
)
from . import equipment_model as model
from .languages import announcement_language, resolve_language
from .tts_languages import tts_language
from .announcement_text import FAULT_LABELS
from .backend_text import translated_text
from .notification_delivery import (
    NotificationDeliveryUnavailable, async_call_notification, delivery_allowed,
)
from .lifecycle import create_background_task, is_stopping

_LOGGER = logging.getLogger(__name__)
_FAULT_END = re.compile(
    r"(?:^|_)(?:error|fault|alarm|failure|problem)"
    r"(?:_code|_status|_message|_description)?$",
    re.IGNORECASE,
)
_ATTR_CODES = ("error_code", "fault_code", "alarm_code", "failure_code",
               "error", "fault", "alarm", "failure", "device_error",
               "active_error", "active_fault")
_ATTR_TEXT = ("error_message", "error_description", "fault_message",
              "fault_description", "alarm_message", "alarm_description",
              "failure_message", "error_info", "fault_info")
_ATTR_LEVEL = ("error_severity", "fault_severity", "severity", "alarm_level")
_EMPTY = frozenset((
    "", "0", "0.0", "off", "false", "none", "null", "no error", "no errors",
    "no fault", "no faults", "ok", "okay", "normal", "healthy",
    "idle", "clear", "cleared", "not detected", "inactive", "success",
    "not present", "not_present", "n/a", "na", "unknown",
))
_UNAVAILABLE = frozenset(("unknown", "unavailable"))
_LEVELS = {"critical": 3, "error": 2, "warning": 1}
# Zigbee/source disconnects require independent, time-confirmed availability
# alerts. Native manufacturer fault signatures intentionally remain separate.
OFFLINE_NOTICE_DELAY_SECONDS = 180
# Genuine Hub errors must not be retried on each controller state write.
_HUB_CANCEL_RETRY_DELAYS = (30, 60, 120, 240, 480, 600)


def _text(value: Any, limit: int = 160) -> str:
    """Keep untrusted physical diagnostic text readable and bounded."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)) and not math.isfinite(value):
        return ""
    if not isinstance(value, (str, int, float)):
        return ""
    return " ".join(str(value).split())[:limit]


def _active(value: Any) -> bool:
    if type(value) is bool:
        return value
    if isinstance(value, (int, float)):
        return math.isfinite(value) and value != 0
    if not isinstance(value, str):
        return False
    text = _text(value).casefold()
    if (not text or text.replace("_", " ").replace("-", " ") in _EMPTY
            or text in _UNAVAILABLE):
        return False
    try:
        if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text):
            return float(text) != 0.0
    except (ValueError, OverflowError):
        return False
    return True


def _detail_text(value: Any) -> str:
    """Render short, structured manufacturer fault details if HA supplies them."""
    if isinstance(value, Mapping):
        pieces = []
        for key, item in list(value.items())[:6]:
            name = _text(key, 36)
            detail = _text(item, 120)
            if name and detail:
                pieces.append(f"{name}: {detail}")
        return "; ".join(pieces)[:400]
    if isinstance(value, (list, tuple)):
        return "; ".join(_text(v, 95) for v in value[:4]
                         if _text(v, 95))[:400]
    return _text(value, 400)


def _severity(attrs: Mapping, value: str = "") -> str:
    label = next((_text(attrs.get(k), 40).casefold()
                  for k in _ATTR_LEVEL if _active(attrs.get(k))), "")
    label = label or value.casefold()
    if any(v in label for v in ("critical", "fatal", "emergency", "severe")):
        return "critical"
    if any(v in label for v in ("warning", "warn", "caution")):
        return "warning"
    return "error"


def fault_entity_id(entity_id: str, entry: Any, state: Any) -> bool:
    """Strict physical HA fault-entity discovery, not fuzzy area matching."""
    domain, dot, object_id = entity_id.partition(".")
    if dot != "." or domain not in ("sensor", "binary_sensor"):
        return False
    if getattr(entry, "platform", None) == DOMAIN:
        return False
    attrs = getattr(state, "attributes", {}) if state is not None else {}
    if (domain == "binary_sensor" and isinstance(attrs, Mapping)
            and attrs.get("device_class") == "problem"):
        return True
    fields = [object_id, getattr(entry, "original_name", None)]
    return any(
        _FAULT_END.search(str(v).lower().replace("-", "_").replace(" ", "_"))
        for v in fields if isinstance(v, str)
    )


def _read_native_error(entity_id: str, state: Any, *, fault_entity: bool) -> dict | None:
    if state is None or getattr(state, "state", None) in _UNAVAILABLE:
        return None
    attrs = getattr(state, "attributes", {})
    if not isinstance(attrs, Mapping):
        return None
    values = [_text(attrs.get(k), 110) for k in _ATTR_CODES if _active(attrs.get(k))]
    descriptors = [_detail_text(attrs.get(k)) for k in _ATTR_TEXT
                   if _active(attrs.get(k)) or isinstance(
                       attrs.get(k), (dict, list, tuple)
                   ) and bool(_detail_text(attrs.get(k)))]
    state_value = _text(getattr(state, "state", None), 110)
    state_active = fault_entity and _active(getattr(state, "state", None))
    # An explicit native error_code=0 takes precedence over a stale
    # descriptive last-error attribute left by the manufacturer's device.
    if (any(key in attrs for key in _ATTR_CODES)
            and not values and not state_active):
        return None
    if not values and not descriptors and not state_active:
        return None
    code = (values[0] if values else state_value if state_active else "")
    if state_active and not values and code.casefold() in ("on", "true", "1"):
        code = "problem"
    detail = descriptors[0] if descriptors else ""
    if not detail and state_active and state_value.casefold() not in (
            "on", "true", "1", "active", "detected", "problem", "error", "fault", "alarm"):
        detail = state_value
    if not code and detail:
        code = "reported_fault"
    severity = _severity(attrs, " ".join((code, detail)))
    info = {}
    for key in ("error_info", "fault_info", "error_detail", "fault_detail",
                "error_data", "fault_data"):
        if len(info) >= 4:
            break
        value = attrs.get(key)
        info_text = _detail_text(value)
        if (_active(value) or isinstance(value, (dict, list, tuple))) and info_text:
            info[key] = info_text[:240]
    return {
        "source_entity_id": entity_id,
        "source_state": state_value,
        "code": code,
        "description": detail,
        "severity": severity,
        "info": info,
    }


def _faults_for(hass: Any, spec: Any, diagnostic_entities: tuple[str, ...]) -> dict:
    faults = []
    unavailable = []
    has_diagnostic = bool(diagnostic_entities)
    for entity in (*spec.source_entities, *diagnostic_entities):
        state = hass.states.get(entity)
        if state is None or getattr(state, "state", None) in _UNAVAILABLE:
            unavailable.append(entity)
            continue
        fault = _read_native_error(
            entity, state, fault_entity=entity in diagnostic_entities,
        )
        if fault is not None:
            faults.append(fault)
    faults.sort(key=lambda f: (
        -_LEVELS[f["severity"]], f["source_entity_id"], f["code"],
    ))
    # Every original HA error is shown at its own entity ID, never represented
    # by a new HEM error sensor. Repeated source and diagnostic data are
    # bounded to avoid filling HA's 16KB Recorder-attribute budget.
    if faults:
        primary = faults[0]
        return {
            "status": primary["severity"],
            "source_entity_id": primary["source_entity_id"],
            "source_state": primary["source_state"],
            "code": primary["code"],
            "description": primary["description"],
            "severity": primary["severity"],
            "info": primary["info"],
            "active_count": len(faults),
            "faults": faults[:3],
            "native_error_entities": list(dict.fromkeys(
                [primary["source_entity_id"], *diagnostic_entities[:8]]
            ))[:9],
            "unavailable_entities": unavailable[:5],
        }
    return {
        "status": "unavailable" if unavailable else
                  "no_fault_reported" if not has_diagnostic else "ok",
        "source_entity_id": diagnostic_entities[0] if diagnostic_entities else None,
        "source_state": "unavailable" if unavailable else None,
        "code": None,
        "description": None,
        "severity": None,
        "info": {},
        "active_count": 0,
        "faults": [],
        "native_error_entities": list(diagnostic_entities[:8]),
        "unavailable_entities": unavailable[:5],
    }


def _signature(report: dict) -> tuple:
    return tuple(sorted(
        (row["source_entity_id"], row["code"], row["description"], row["severity"])
        for row in report.get("faults", ())
    ))


def _notification_text(spec: Any, report: dict, area_name: str,
                       language: str = "en") -> tuple[str, str]:
    labels = FAULT_LABELS[resolve_language(language)]
    name = _text(spec.name, 96) or labels["fallback_device"]
    title = labels["title"].format(name=name)
    rows = [
        f"{labels['device']}: {name}",
        f"{labels['room']}: {_text(area_name, 96)}",
    ]
    for fault in report.get("faults", ())[:4]:
        rows += [
            f"{labels['source']}: {fault['source_entity_id']}",
            f"{labels['severity']}: {fault['severity']}",
            f"{labels['error']}: {fault['code'] or labels['fallback_error']}",
        ]
        if fault["description"]:
            rows.append(f"{labels['details']}: {fault['description']}")
        rows.extend(f"{key}: {value}" for key, value in fault["info"].items())
    rows.append(labels["inspect"])
    return title, "\n".join(rows)[:2800]


def _requested_operation(pending: Mapping, state: Any, language: str,
                         hass: Any) -> str:
    """Describe the actual native command without exposing its service ID."""
    from .device_command_text import OPERATION_LABELS
    labels = OPERATION_LABELS[resolve_language(language)]
    context = pending.get("retry_context")
    context = context if isinstance(context, Mapping) else {}
    data = pending.get("data")
    data = data if isinstance(data, Mapping) else {}
    expected = pending.get("expected")
    expected = expected if isinstance(expected, Mapping) else {}
    service = pending.get("service")
    mode = data.get("hvac_mode") if service == "set_hvac_mode" else context.get("mode")
    mode = mode if isinstance(mode, str) else "automatic"
    if service == "turn_off" or expected.get("state") == "off":
        operation = labels["off"]
    elif service == "turn_on":
        operation = labels["on"]
        if mode in labels and mode not in ("automatic", "on", "off"):
            operation += " · " + labels[mode]
    elif service in ("set_percentage", "set_fan_mode"):
        operation = labels["fan_only"]
    else:
        operation = labels.get(mode, _text(mode, 80)) or labels["automatic"]

    values = []
    attrs = getattr(state, "attributes", {})
    unit = attrs.get("temperature_unit") if isinstance(attrs, Mapping) else None
    if unit not in ("°C", "°F", "K"):
        unit = getattr(getattr(getattr(hass, "config", None), "units", None),
                       "temperature_unit", None)
    for key in ("temperature", "target_temp_low", "target_temp_high", "humidity", "percentage", "value"):
        value = _text(data.get(key), 48)
        if not value:
            continue
        if key in ("humidity", "percentage"):
            value += "%"
        elif key in ("temperature", "target_temp_low", "target_temp_high") and unit in ("°C", "°F", "K"):
            value += " " + unit
        values.append(value)
    for key in ("fan_mode", "preset_mode", "mode"):
        value = _text(data.get(key), 80)
        if value and value != mode:
            values.append(labels.get(value, value))
    return " · ".join((operation, *values))


def _registered_source(hass: Any, spec: Any) -> bool:
    """A missing/replaced registry identity is not a physical outage."""
    from homeassistant.helpers import entity_registry as er
    registry = er.async_get(hass)
    for entity in spec.source_entities:
        record = registry.async_get(entity)
        if (record is None or getattr(record, "platform", None) == DOMAIN
                or getattr(record, "device_id", None) != spec.source_device_id):
            return False
    if spec.source_device_id:
        try:
            from homeassistant.helpers import device_registry as dr
        except ImportError:
            pass  # Lightweight policy tests supply only the entity registry.
        else:
            if dr.async_get(hass).async_get(spec.source_device_id) is None:
                return False
    return True


async def async_announce_nonresponse(manager: Any, spec: Any, pending: dict) -> None:
    """Announce one already-journaled unconfirmed command, never operate it.

    The controller freezes the attempt count and marks this command episode
    before scheduling this callback. Revalidate ownership and live preferences
    after that scheduling boundary; a superseded command cannot speak later.
    """
    if not isinstance(pending, dict) or not _registered_source(manager.hass, spec):
        return
    cfg = model.settings(manager, spec)
    runtime = getattr(manager, "equipment", None)
    record = getattr(runtime, "_record", lambda _spec: {})(spec)
    attempts = pending.get("nonresponse_attempts", pending.get("attempts"))
    if (pending.get("retry_policy") != "automatic_minute"
            or pending.get("nonresponse_notified") is not True
            or type(attempts) is not int or attempts < 3
            or cfg.get("announce_device_errors", True) is not True
            or cfg.get("control_mode") not in ("automatic", "pid")
            or record.get("pending") is not pending or record.get("paused")
            or not getattr(runtime, "_active", False)
            or not getattr(runtime, "_ready", False)
            or pending.get("entity") not in spec.source_entities):
        return
    from homeassistant.helpers import area_registry as ar
    from .device_command_text import NONRESPONSE_TEXT
    hass = manager.hass
    area = ar.async_get(hass).async_get_area(spec.area_id)
    area_name = _text(getattr(area, "name", None) or spec.area_id, 96)
    state = hass.states.get(pending["entity"])
    language = announcement_language(hass, manager.settings.get("language", "auto"))
    name = (_text(getattr(state, "name", None), 120) or _text(spec.name, 120)
            or FAULT_LABELS[language]["fallback_device"])
    message = NONRESPONSE_TEXT[language].format(
        name=name, room=area_name, attempts=attempts,
        operation=_requested_operation(pending, state, language, hass),
    )
    await _deliver_device_notice(manager, spec, f"HEM · {name}", message, language,
                                 area_name=area_name, kind="command_nonresponse")


class NativeDeviceFaultMonitor:
    """One event-driven monitor per HEM config entry; no second fault entity."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self.hass = manager.hass
        self.active = False
        self._specs: dict[str, Any] = {}
        self._native_ids: dict[str, tuple[str, ...]] = {}
        self._by_entity: dict[str, set[str]] = {}
        self._latest: dict[str, dict] = {}
        self._last_active: dict[str, dict] = {}
        self._fingerprints: dict[str, tuple] = {}
        self._seen_device_alerts: dict[str, tuple] = {}
        self._tasks: set[asyncio.Task] = set()
        self._offline_tasks: dict[str, asyncio.Task] = {}
        self._offline_notified: set[str] = set()
        self._native_notified: dict[str, str] = {}
        self._queued_jobs: dict[str, dict] = {}
        self._cancelling_jobs: set[str] = set()
        self._cancel_retry: dict[str, tuple[int, float]] = {}
        self._store = None
        self._store_restored = False
        self._store_lock = asyncio.Lock()
        # Track sustained physical outages independently from native faults.
        # Log once per episode and once after actual physical reconnection.
        self._offline_logged: set[str] = set()

    def _snapshot(self) -> dict:
        return {"offline_notified": sorted(self._offline_notified),
                "native_notified": dict(self._native_notified),
                "queued_jobs": deepcopy(self._queued_jobs)}

    async def async_restore(self) -> None:
        """Restore the outage episode before monitoring starts."""
        try:
            from homeassistant.helpers.storage import Store
        except ImportError:
            return
        try:
            self._store = Store(self.hass, 1,
                f"{DOMAIN}.device_faults_{self.manager.entry.entry_id}")
            saved = await self._store.async_load()
            if isinstance(saved, dict):
                self._offline_notified = {key for key in saved.get("offline_notified", [])
                                          if isinstance(key, str)}
                self._native_notified = {key: value for key, value in
                    saved.get("native_notified", {}).items()
                    if isinstance(key, str) and isinstance(value, str)}
                self._queued_jobs = {key: value for key, value in
                    saved.get("queued_jobs", {}).items()
                    if isinstance(key, str) and isinstance(value, dict)}
            self._store_restored = True
        except Exception:
            _LOGGER.exception("Could not restore HEM device notice episodes")

    async def _save_notices(self) -> bool:
        if self._store is None:
            return True  # Source-isolated tests; production has HA Store.
        if not self._store_restored:
            return False
        async with self._store_lock:
            try:
                await self._store.async_save(self._snapshot())
                return True
            except Exception:
                _LOGGER.exception("Could not persist HEM device notice episodes")
                return False

    def _notice_changed(self) -> None:
        if self._store is not None and self._store_restored and self.active:
            self._store.async_delay_save(self._snapshot, 1)

    def notice_marker(self, spec: Any, kind: str) -> str | None:
        """Return the exact still-current fault episode, not just its name."""
        if (not self.active or not _registered_source(self.hass, spec)
                or model.settings(self.manager, spec).get("announce_device_errors", True) is not True):
            return None
        if kind == "native_unavailable":
            return "offline" if self._offline_sources(spec) else None
        if kind == "native_fault":
            signature = self._fingerprints.get(spec.identifier)
            return repr(signature) if signature else None
        if kind == "command_nonresponse":
            records = getattr(self.manager.equipment, "records", {})
            record = records.get(spec.identifier, {})
            pending = record.get("pending")
            if (isinstance(pending, dict) and pending.get("nonresponse_notified") is True
                    and not record.get("paused")):
                return repr((pending.get("entity"), pending.get("service"), pending.get("when")))
        return None

    async def remember_job(self, spec: Any, kind: str, marker: str | None, job_id: str) -> None:
        """Persist the exact Hub ACK so a later recovery can cancel that job."""
        if not isinstance(job_id, str) or not job_id:
            return
        self._queued_jobs[job_id] = {
            "controller": spec.identifier, "physical": spec.source_device_id,
            "sources": list(spec.source_entities), "kind": kind, "marker": marker,
        }
        await self._save_notices()
        self.reconcile_queued_notices()

    def reconcile_queued_notices(self) -> None:
        """Cancel only our own invalidated Hub jobs, never another sender's."""
        if not self.active or not delivery_allowed(self.hass):
            return
        if not self.hass.services.has_service("announcement_hub", "cancel"):
            return
        now = monotonic()
        for job_id, job in tuple(self._queued_jobs.items()):
            retry = self._cancel_retry.get(job_id)
            if job_id in self._cancelling_jobs or (retry is not None and now < retry[1]):
                continue
            spec = self._specs.get(job.get("controller"))
            current = (self.notice_marker(spec, job.get("kind")) if spec is not None
                       and spec.source_device_id == job.get("physical")
                       and list(spec.source_entities) == job.get("sources") else None)
            if current is not None and current == job.get("marker"):
                continue
            self._cancelling_jobs.add(job_id)
            task = create_background_task(
                self.hass, self.manager.entry, self._cancel_notice(job_id),
                f"{DOMAIN} cancel obsolete Hub notice {job_id}",
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            # Also release the in-flight marker if cancelled before the task
            # first runs (its coroutine's finally block would not execute).
            task.add_done_callback(lambda _task, job_id=job_id: self._cancelling_jobs.discard(job_id))

    async def _cancel_notice(self, job_id: str) -> None:
        from .hub_delivery import async_cancel_hub_job

        try:
            await async_cancel_hub_job(self.hass, job_id)
        except NotificationDeliveryUnavailable:
            return  # Do not back off or log for a normal HA lifecycle transition.
        except asyncio.CancelledError:
            raise
        except Exception:
            prior = self._cancel_retry.get(job_id)
            index = min(prior[0] + 1, len(_HUB_CANCEL_RETRY_DELAYS) - 1) if prior else 0
            delay = _HUB_CANCEL_RETRY_DELAYS[index]
            self._cancel_retry[job_id] = (index, monotonic() + delay)
            log = _LOGGER.debug if prior else _LOGGER.warning
            log("Unable to cancel obsolete HEM Hub notice %s; retry no sooner than %ss",
                job_id, delay, exc_info=True)
        else:
            self._queued_jobs.pop(job_id, None)
            self._cancel_retry.pop(job_id, None)
            await self._save_notices()

    def start(self) -> None:
        if is_stopping(self.hass):
            return
        self.active = True
        self.refresh(baseline=True)

    def quiesce(self, *, shutdown: bool = False) -> None:
        """Stop scheduling immediately; retain task references for the drain."""
        self.active = False
        tasks = tuple(self._tasks) + tuple(self._offline_tasks.values())
        for task in tasks:
            task.cancel()

    async def async_stop(self, *, shutdown: bool = False) -> None:
        self.quiesce(shutdown=shutdown)
        tasks = tuple(self._tasks) + tuple(self._offline_tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._offline_tasks.clear()
        if self._store_restored:
            await self._save_notices()
        self._offline_notified.clear()
        self._native_notified.clear()
        self._queued_jobs.clear()
        self._cancelling_jobs.clear()
        self._cancel_retry.clear()
        self._offline_logged.clear()
        self._specs.clear()
        self._by_entity.clear()

    def _fault_index(self) -> tuple[dict, dict, dict]:
        from homeassistant.helpers import entity_registry as er
        registry = er.async_get(self.hass)
        spec_list = tuple(spec for spec in model.specs(self.manager)
                          if _registered_source(self.hass, spec))
        specs = {spec.identifier: spec for spec in spec_list}
        found = defaultdict(list)
        watched = defaultdict(set)
        if not specs:
            return specs, {}, {}
        # One cached registry walk when relevant registry topology changes,
        # never on a temperature or humidity sample/event.
        for entry in registry.entities.values():
            entity_id = getattr(entry, "entity_id", None)
            device_id = getattr(entry, "device_id", None)
            if not device_id or not isinstance(entity_id, str):
                continue
            if getattr(entry, "disabled_by", None) is not None:
                continue
            if not entity_id.startswith(("sensor.", "binary_sensor.")):
                continue
            native_state = self.hass.states.get(entity_id)
            if not fault_entity_id(entity_id, entry, native_state):
                continue
            for spec in spec_list:
                if spec.source_device_id != device_id:
                    continue
                # Same HA registered device, never a similarly named
                # device merely located in the same room.
                if getattr(entry, "area_id", None) not in (None, spec.area_id):
                    continue
                found[spec.identifier].append(entity_id)
        for spec in spec_list:
            for entity in spec.source_entities:
                watched[entity].add(spec.identifier)
            for entity in found[spec.identifier]:
                watched[entity].add(spec.identifier)
            # An intentionally OFF, verified external relay suppresses a
            # native-unavailable alarm. When it turns ON again while the
            # native appliance stays offline, the change itself must trigger
            # a new debounce even if the native source never sends an event.
            upstream = model.settings(self.manager, spec).get("power_switch_entity")
            if isinstance(upstream, str) and upstream.startswith("switch."):
                watched[upstream].add(spec.identifier)
        return (
            specs,
            {key: tuple(sorted(set(value))) for key, value in found.items()},
            dict(watched),
        )

    def refresh(self, *, baseline: bool = False) -> None:
        if not self.active or is_stopping(self.hass):
            return
        try:
            specs, diagnostics, watched = self._fault_index()
        except (ImportError, AttributeError, TypeError):
            _LOGGER.debug("HEM physical error entity registry not yet available", exc_info=True)
            return
        self._specs = specs
        self._native_ids = diagnostics
        self._by_entity = watched
        for identifier, spec in specs.items():
            self._refresh_spec(spec, baseline=baseline)
        for identifier in tuple(self._latest):
            if identifier not in specs:
                self._latest.pop(identifier, None)
                self._last_active.pop(identifier, None)
                self._fingerprints.pop(identifier, None)
        self._sync_offline_alerts()

    def _verified_supply_off(self, spec: Any) -> bool:
        """Only a live report from the assigned physical relay explains an outage."""
        upstream = model.settings(self.manager, spec).get("power_switch_entity")
        if not isinstance(upstream, str) or not upstream.startswith("switch."):
            return False
        supply = self.hass.states.get(upstream)
        if (supply is None or supply.state != "off"
                or (getattr(supply, "attributes", {}) or {}).get("restored") is True):
            return False
        from .equipment_power_switch import relay_identity
        return relay_identity(self.hass, spec, upstream) is not None

    def _offline_sources(self, spec: Any) -> tuple[str, ...]:
        """Native selected endpoints only; optional diagnostics never count.

        An intentionally OFF, verified external supply explains a native
        disconnect. A battery TRV has no supply and is always monitored.
        No read or notification here ever authorizes a device command.
        """
        missing = tuple(entity for entity in spec.source_entities
                        if (state := self.hass.states.get(entity)) is None
                        or state.state in _UNAVAILABLE)
        return () if missing and self._verified_supply_off(spec) else missing

    def _offline_problems(self) -> dict[str, tuple[Any, tuple[str, ...]]]:
        """Deduplicate independent controller channels by physical HA device."""
        problems = {}
        for spec in self._specs.values():
            if (not _registered_source(self.hass, spec)
                    or model.settings(self.manager, spec).get("announce_device_errors", True) is not True):
                continue
            missing = self._offline_sources(spec)
            if missing:
                key = spec.source_device_id or spec.identifier
                if key in problems:
                    previous_spec, previous_sources = problems[key]
                    problems[key] = (previous_spec, tuple(dict.fromkeys((*previous_sources, *missing))))
                else:
                    problems[key] = (spec, missing)
        return problems

    def _sync_offline_alerts(self) -> None:
        """Start one debounced notice per physical outage, never per HA sample."""
        if not self.active or not delivery_allowed(self.hass):
            return
        problems = self._offline_problems()
        for key, task in tuple(self._offline_tasks.items()):
            if key not in problems:
                self._offline_tasks.pop(key, None)
                task.cancel()
        for key in self._offline_logged - problems.keys():
            # No "recovered" log when the user merely turned a verified
            # external supply OFF, disabled alerts, or deselected the device.
            # Recovery requires an actual reachable native HA source.
            specs = tuple(spec for spec in self._specs.values()
                          if (spec.source_device_id or spec.identifier) == key)
            if specs and all(
                (state := self.hass.states.get(source)) is not None
                and state.state not in _UNAVAILABLE
                for spec in specs for source in spec.source_entities
            ):
                _LOGGER.info(
                    "HEM physical device %s (%s) is available again",
                    specs[0].name, specs[0].area_id,
                )
            self._offline_logged.discard(key)
        # A temporary relay-off or notification setting change is not a new
        # physical outage. Rearm only after real native recovery or removal.
        prior = set(self._offline_notified)
        for key in prior - problems.keys():
            related = [spec for spec in self._specs.values()
                       if (spec.source_device_id or spec.identifier) == key
                       and _registered_source(self.hass, spec)]
            if not related or all(
                (state := self.hass.states.get(source)) is not None
                and state.state not in _UNAVAILABLE
                and not (getattr(state, "attributes", {}) or {}).get("restored")
                for spec in related for source in spec.source_entities
            ):
                self._offline_notified.discard(key)
        if prior != self._offline_notified:
            self._notice_changed()
        self.reconcile_queued_notices()
        for key in problems:
            if key in self._offline_notified or key in self._offline_tasks:
                continue
            # A 180-second debounce starts only after HA is running and must
            # not hold startup or shutdown. The monitor also owns cancellation.
            name = f"{DOMAIN} offline-device debounce {key}"
            task = create_background_task(
                self.hass, self.manager.entry, self._announce_offline_after_delay(key), name,
            )
            self._offline_tasks[key] = task

    async def _announce_offline_after_delay(self, device_key: str) -> None:
        """Require sustained unavailability and live notification authority."""
        try:
            await asyncio.sleep(OFFLINE_NOTICE_DELAY_SECONDS)
            if not self.active or not delivery_allowed(self.hass):
                return
            problem = self._offline_problems().get(device_key)
            if problem is None:
                return
            spec, missing = problem
            # Native-fault deduplication and battery-independent connectivity
            # alerts have separate lifecycles and never clear each other.
            from homeassistant.helpers import area_registry as ar
            area = ar.async_get(self.hass).async_get_area(spec.area_id)
            room = _text(getattr(area, "name", None) or spec.area_id, 96)
            language = announcement_language(
                self.hass, self.manager.settings.get("language", "auto")
            )
            label_variants = {
                "en": ("Device unavailable", "The physical device {name} in {room} "
                       "has remained unavailable for at least 3 minutes. "
                       "Check its batteries if battery-powered, Zigbee connectivity "
                       "and the native Home Assistant integration. "
                       "No commands are sent to the disconnected device."),
                "de": ("Gerät nicht verfügbar", "Das physische Gerät {name} in {room} "
                       "ist seit mindestens 3 Minuten nicht verfügbar. "
                       "Prüfe gegebenenfalls die Batterien, die Zigbee-Verbindung "
                       "und die ursprüngliche Home-Assistant-Integration. "
                       "An das getrennte Gerät werden keine Befehle gesendet."),
                "el": ("Μη διαθέσιμη συσκευή", "Η φυσική συσκευή {name} στο δωμάτιο {room} "
                       "δεν είναι διαθέσιμη για τουλάχιστον 3 λεπτά. "
                       "Ελέγξτε τις μπαταρίες, εφόσον χρησιμοποιεί, τη σύνδεση Zigbee "
                       "και την αρχική ενσωμάτωση του Home Assistant. "
                       "Δεν αποστέλλονται εντολές στην αποσυνδεδεμένη συσκευή."),
            }
            labels = label_variants.get(resolve_language(language))
            if labels is None:
                labels = tuple(translated_text(text, language) for text in label_variants["en"])
            name = _text(spec.name, 96) or translated_text("Device", language)
            title = f"HEM · {labels[0]} · {name}"
            sources = ", ".join(missing[:8])
            message = labels[1].format(name=name, room=room)
            if sources:
                message += f"\n{translated_text('Sources', language)}: {sources}"
            # Deduplicate the episode before the async transport call.
            # A Hub rejection must not cause local duplicate fallback/retries.
            self._offline_notified.add(device_key)
            # Save before invoking a transport. A restart cannot create
            # another episode for this same still-unavailable physical ID.
            if not await self._save_notices():
                self._offline_notified.discard(device_key)
                return
            if not self.active or self._offline_problems().get(device_key) is None:
                return
            if device_key not in self._offline_logged:
                _LOGGER.info(
                    "HEM physical device %s (%s) unavailable for at least %s seconds: %s",
                    name, room, OFFLINE_NOTICE_DELAY_SECONDS, sources,
                )
                self._offline_logged.add(device_key)
            accepted = await _deliver_device_notice(
                self.manager, spec, title, message, language,
                area_name=room, kind="native_unavailable",
            )
            if not accepted:
                _LOGGER.warning(
                    "HEM device-unavailable alert for %s (%s) was not accepted "
                    "by any configured notification transport", name, room,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Unable to announce sustained physical device unavailability")
        finally:
            if self._offline_tasks.get(device_key) is asyncio.current_task():
                self._offline_tasks.pop(device_key, None)

    def _refresh_spec(self, spec: Any, *, baseline: bool = False) -> None:
        if not _registered_source(self.hass, spec):
            return
        identifier = spec.identifier
        report = _faults_for(
            self.hass, spec, self._native_ids.get(identifier, ()),
        )
        if (report["status"] == "unavailable" and spec.source_entities
                and all((state := self.hass.states.get(entity)) is None
                        or state.state in _UNAVAILABLE for entity in spec.source_entities)
                and self._verified_supply_off(spec)):
            # An unavailable bucket/fault sensor while the entire appliance is
            # deliberately unpowered is neither a fault nor an all-clear.
            report["status"] = "expected_power_off"
        fingerprint = _signature(report)
        previous = self._fingerprints.get(identifier)
        prior = self._latest.get(identifier)
        missing_evidence = report["status"] in ("unavailable", "expected_power_off")
        if missing_evidence:
            previous_fault = self._last_active.get(identifier)
            if previous_fault:
                report["last_known_fault"] = {
                    key: previous_fault.get(key) for key in
                    ("source_entity_id", "code", "description", "severity")
                }
        elif fingerprint:
            self._last_active[identifier] = dict(report)
        elif report["status"] == "ok" or report["status"] == "no_fault_reported":
            self._last_active.pop(identifier, None)
        # Unavailable reads must not clear a previous active fault signature.
        if not missing_evidence:
            self._fingerprints[identifier] = fingerprint
            if not fingerprint:
                # Rearm an identical future occurrence only after ALL
                # independent channels of this same physical product have
                # recovered. Do not duplicate current errors from siblings.
                device_key = spec.source_device_id or identifier
                if not any(
                    self._fingerprints.get(other.identifier)
                    for other in self._specs.values()
                    if (other.source_device_id or other.identifier) == device_key
                ):
                    self._seen_device_alerts.pop(device_key, None)
                    related = [other for other in self._specs.values()
                               if (other.source_device_id or other.identifier) == device_key]
                    if all((report if other.identifier == identifier else
                            self._latest.get(other.identifier, {})).get("status")
                           in ("ok", "no_fault_reported") for other in related):
                        if self._native_notified.pop(device_key, None) is not None:
                            self._notice_changed()
        self._latest[identifier] = report
        if prior != report:
            updates = getattr(getattr(self.manager, "equipment", None),
                              "_presentation_updates", None)
            if updates is not None:
                updates.request(identifier)
        if (baseline or not delivery_allowed(self.hass)
                or not fingerprint or fingerprint == previous
                or not model.settings(self.manager, spec).get(
                    "announce_device_errors", True
                )):
            return
        # Shared native diagnostic entities may belong to multiple logical
        # HEM channels of the same physical product. Announce one physical
        # fault, not one duplicate per logical controller.
        device_key = spec.source_device_id or identifier
        device_signature = (device_key, fingerprint)
        if (self._seen_device_alerts.get(device_key) == device_signature
                or self._native_notified.get(device_key) == repr(fingerprint)):
            return
        self._seen_device_alerts[device_key] = device_signature
        self._native_notified[device_key] = repr(fingerprint)
        task = create_background_task(
            self.hass, self.manager.entry,
            self._announce(spec, fingerprint, dict(report)),
            f"{DOMAIN} device fault {device_key}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def state_changed(self, entity_id: Any) -> None:
        if not self.active or is_stopping(self.hass) or not isinstance(entity_id, str):
            return
        watched = set(self._by_entity.get(entity_id, ()))
        if entity_id.startswith("switch."):
            # External power assignment may change without a HA entity
            # registry event. Pick up the *current* configured relay even if
            # the cached fault index still refers to the old relay.
            watched.update(
                spec.identifier for spec in self._specs.values()
                if model.settings(self.manager, spec).get("power_switch_entity")
                == entity_id
            )
        for identifier in watched:
            spec = self._specs.get(identifier)
            if spec is not None:
                self._refresh_spec(spec)
        if watched:
            self._sync_offline_alerts()

    def details(self, spec: Any) -> dict:
        return dict(self._latest.get(spec.identifier, {
            "status": "unverified",
            "source_entity_id": None,
            "code": None, "description": None,
            "active_count": 0,
            "native_error_entities": [],
        }))

    async def async_set_announcements(self, spec: Any, enabled: bool) -> None:
        """One HEM configuration write, with no physical source required."""
        from homeassistant.exceptions import HomeAssistantError
        if type(enabled) is not bool or not self.active:
            raise HomeAssistantError("Device error announcement controls are unavailable")
        from .config_data import mutable_copy
        if not any(
            current.identifier == spec.identifier and
            current.area_id == spec.area_id and
            current.source_device_id == spec.source_device_id and
            current.source_entities == spec.source_entities
            for current in model.specs(self.manager)
        ):
            raise HomeAssistantError("Device identity changed; cannot update error notifications")
        lock = getattr(self.manager, "_device_settings_write_lock", None)
        if lock is None:
            lock = self.manager._device_settings_write_lock = asyncio.Lock()
        async with lock:
            if not self.active or spec.identifier not in self._specs:
                raise HomeAssistantError("Device is no longer monitored")
            options = mutable_copy(self.manager.entry.options)
            profiles = mutable_copy(self.manager.settings.get(model.SETTINGS, {}))
            if not isinstance(profiles, dict):
                profiles = {}
            old = profiles.get(spec.identifier)
            profile = dict(old) if isinstance(old, dict) else {}
            profile["announce_device_errors"] = enabled
            profiles[spec.identifier] = profile
            options[model.SETTINGS] = profiles
            self.hass.config_entries.async_update_entry(
                self.manager.entry, options=options,
            )
        self.manager.equipment._presentation_updates.request(spec.identifier)
        self._sync_offline_alerts()

    async def _announce(self, spec: Any, fingerprint: tuple,
                        report: dict) -> None:
        if (not self.active or not delivery_allowed(self.hass)
                or not _registered_source(self.hass, spec)):
            return
        if not model.settings(self.manager, spec).get(
                "announce_device_errors", True):
            return
        # Do not deliver a stale fault after the same physical source has
        # recovered while its queued notification awaited the event loop.
        if self._fingerprints.get(spec.identifier) != fingerprint:
            return
        if not await self._save_notices():
            return
        if self._fingerprints.get(spec.identifier) != fingerprint or not self.active:
            return
        from homeassistant.helpers import area_registry as ar
        area = ar.async_get(self.hass).async_get_area(spec.area_id)
        area_name = (getattr(area, "name", None) or spec.area_id)
        config = self.manager.settings
        language = announcement_language(self.hass, config.get("language", "auto"))
        title, message = _notification_text(spec, report, area_name, language)
        await _deliver_device_notice(
            self.manager, spec, title, message, language,
            area_name=area_name, kind="native_fault",
        )


async def _deliver_device_notice(manager: Any, spec: Any, title: str,
                                 message: str, language: str, *,
                                 area_name: str, kind: str) -> bool:
    """Return confirmed delivery/queue acceptance without duplicate routing.

    While Announcement Hub is running it owns delivery exclusively, even
    when it rejects a request. Native fallback is only used when Hub is not
    selected/available.
    """
    hass, config = manager.hass, manager.settings
    if not delivery_allowed(hass) or not _registered_source(hass, spec):
        return False
    from .hub_delivery import hub_available, async_submit_hub, hub_ai_options
    if config.get(CONF_HUB) is True and hub_available(hass):
        # Hub owns AI, routing, occupancy, retry and visual/TTS fallback.
        # Its rejection is not permission for duplicate local delivery.
        payload = {
            "title": title, "area": [area_name],
            "level": "warning", "text": message,
            "language": language, **hub_ai_options(config),
        }
        monitor = getattr(manager, "faults", None)
        if monitor is not None and getattr(monitor, "_store_restored", False):
            marker = monitor.notice_marker(spec, kind)
            if marker is None:
                return False
            async def accepted(job_id):
                await monitor.remember_job(spec, kind, marker, job_id)
            return await async_submit_hub(hass, payload, on_accepted=accepted)
        return await async_submit_hub(hass, payload)
    notified = False
    notify_targets = manager._targets_in_room(
        config.get(CONF_NOTIFY_TARGETS, []), spec.area_id
    )
    if (notify_targets
            and hass.services.has_service("notify", "send_message")):
        try:
            await async_call_notification(hass,
                "notify", "send_message", {"title": title, "message": message},
                target={"entity_id": notify_targets},
            )
            notified = True
        except NotificationDeliveryUnavailable:
            return False
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Unable to send HEM device notice to configured notifications")
    tts_engine = config.get(CONF_TTS_ENGINE)
    if (config.get(CONF_AUTO_TTS) is True and tts_engine
            and hass.services.has_service("tts", "speak")):
        targets = manager._targets_in_room(
            config.get(CONF_MEDIA_PLAYERS, []), spec.area_id
        )
        if targets:
            try:
                await async_call_notification(hass,
                    "tts", "speak",
                    {"media_player_entity_id": targets, "message": message,
                     "language": tts_language(hass, tts_engine,
                                              config.get("language", "auto"),
                                              text_language=language)},
                    target={"entity_id": tts_engine},
                )
                notified = True
            except NotificationDeliveryUnavailable:
                return False
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Unable to speak HEM device notice")
    # A persistent HA notification is a single per-physical-device visual
    # fallback when no configured native channel could deliver it.
    if not notified and hass.services.has_service(
            "persistent_notification", "create"):
        digest = hashlib.sha256(
            f"{manager.entry.entry_id}:{spec.source_device_id or spec.identifier}".encode()
        ).hexdigest()[:24]
        try:
            await async_call_notification(hass,
                "persistent_notification", "create", {
                    "notification_id": f"hem_{kind}_{digest}",
                    "title": title, "message": message,
                },
            )
            notified = True
        except NotificationDeliveryUnavailable:
            return False
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Unable to show HEM device notice in Home Assistant")
    return notified
