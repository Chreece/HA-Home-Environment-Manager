"""Home Environment Manager-to-Announcement Hub message handoff.

The Advisor owns the actionable recommendation, text, and Home Assistant room
name, but never selects a Hub device, room-policy fallback, or occupancy
restriction. When Hub is running, rejected submissions are errors under Hub
ownership, not instructions to send a parallel HA notification.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .ai_rewrite import DEFAULT_AGENT, ai_effectively_enabled
from .const import CONF_AI_AGENT
from .notification_delivery import (
    NotificationDeliveryUnavailable, async_call_notification, delivery_allowed,
)

_LOGGER = logging.getLogger(__name__)
HUB_DOMAIN = "announcement_hub"
HUB_ACTION = "announcement_hub"
HUB_RESPONSE_TIMEOUT = 120  # Safety bound for Hub acknowledgement, not an AI limit.


def hub_ai_options(settings: Any) -> dict[str, Any]:
    """Keep HEM's AI opt-in authoritative for every Hub announcement.

    Send source facts in rewrite mode. Hub owns the rewrite, its provider
    fallback and delivery; HEM must not rewrite the same message first.
    An explicit False also overrides a Hub-wide enabled default.
    """
    enabled = ai_effectively_enabled(settings)
    options: dict[str, Any] = {"use_ai": enabled, "ai_mode": "rewrite"}
    agent = str(settings.get(CONF_AI_AGENT, DEFAULT_AGENT) or DEFAULT_AGENT)
    if enabled and agent != DEFAULT_AGENT:
        options["ai_agent"] = agent
    return options


def _hub_entries(hass: Any) -> list[Any]:
    getter = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    if not callable(getter):
        return []
    try:
        return list(getter(HUB_DOMAIN))
    except (TypeError, ValueError, AttributeError):
        return []


def hub_installed(hass: Any) -> bool:
    """Only a configured Announcement Hub instance enables the GUI option."""
    return bool(_hub_entries(hass))


def hub_available(hass: Any) -> bool:
    """Require an installed, loaded Hub with a registered notify action."""
    entries = _hub_entries(hass)
    if not entries or not hass.services.has_service("notify", HUB_ACTION):
        return False
    hub_data = getattr(hass, "data", {}).get(HUB_DOMAIN) or {}
    manager = hub_data.get("manager") if isinstance(hub_data, dict) else None
    if manager is not None:
        return bool(getattr(manager, "running", False))
    # Support older/newer Hub versions where the runtime manager is private.
    return any(
        str(getattr(getattr(entry, "state", ""), "value", getattr(entry, "state", ""))).lower()
        == "loaded"
        for entry in entries
    )


def make_hub_payload(
    recommendation: Any, title: str, message: str, *,
    speech: bool, visual: bool, language: str,
    use_ai: bool, agent_id: str,
) -> dict[str, Any]:
    """Forward original text and the room's actual HA name to Hub.

    Hub accepts both IDs and names. Use the area name already resolved by
    Advisor's HA area registry, preserving umlauts and user renames. Hub owns
    physical outputs, fallback routing, AI, queueing and occupancy policy.
    The shared "text" field is used whenever both channels were selected;
    single-channel calls retain channel-specific fields so one cannot
    accidentally enable the other via Hub's shared-text semantics.
    Callers resolve HEM's automatic language against HA before this handoff
    so Hub's own default cannot change the announcement's text or voice.
    """
    data: dict[str, Any] = {
        "title": title,
        "area": [recommendation.area_name],
        # Measured air-quality needs and equipment-related opening requests
        # require user action just like closing advice. Do not silently lose
        # their speech at Hub's warning-level TTS threshold. Timing-only
        # wake/return nudges remain informational.
        "level": ("info" if recommendation.action == "open"
                  and not getattr(recommendation,"cautions",())
                  and not getattr(recommendation,"wait_seconds",0)
                  and bool(getattr(recommendation,"reasons",()))
                  and all(reason.code in ("air_refresh_wake","air_refresh_return")
                          for reason in recommendation.reasons)
                  else "warning"),
        "use_ai": bool(use_ai),
        "ai_mode": "rewrite",
    }
    if speech and visual:
        data["text"] = message
    elif speech:
        data["text_tts"] = message
    elif visual:
        data["text_notify"] = message
    if language and language != "auto":
        data["language"] = language
    if use_ai and agent_id and agent_id != "default":
        data["ai_agent"] = agent_id
    return data


async def async_submit_hub(hass: Any, payload: dict[str, Any], *, on_accepted=None) -> bool:
    """Report whether Hub actually queued the submitted message.

    Hub's accepted=True is authoritative; do not inspect its routes or AI
    result. Current Hub versions persist the original before asynchronous AI;
    the response timeout also supports older versions rewriting before ACK.
    A rejection returns False but must NEVER make
    Advisor produce an additional native notification while Hub is live.
    """
    if not delivery_allowed(hass) or not hub_available(hass):
        return False
    try:
        reply = await async_call_notification(hass,
            "notify", HUB_ACTION, payload, return_response=True,
            timeout=HUB_RESPONSE_TIMEOUT,
        )
    except NotificationDeliveryUnavailable:
        return False
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.warning("Announcement Hub did not accept announcement (no Advisor fallback while Hub is running): %s", err)
        return False
    if not isinstance(reply, dict) or reply.get("accepted") is not True:
        _LOGGER.warning("Announcement Hub did not acknowledge queue acceptance; native fallback suppressed while Hub is running")
        return False
    if callable(on_accepted) and isinstance(reply.get("job_id"), str):
        await on_accepted(reply["job_id"])
    # Hub is the delivery authority. Its acknowledgement means the job has
    # been queued, regardless of output details (which Hub may resolve later).
    # Never retry locally after accepted=True: that would duplicate alerts.
    _LOGGER.debug(
        "Announcement Hub accepted queued job %s (status=%s)",
        reply.get("job_id", "unknown"),
        reply.get("status", "unknown"),
    )
    return True


async def async_cancel_hub_job(hass: Any, job_id: str) -> None:
    """Cancel an owned Hub job, or succeed if it already left the queue.

    Hub uses a validation error, not a status response, when the exact job
    is no longer active or pending. Other exceptions must remain retryable.
    """
    try:
        await async_call_notification(hass, HUB_DOMAIN, "cancel", {"job_id": job_id})
    except (NotificationDeliveryUnavailable, asyncio.CancelledError):
        raise
    except Exception as err:
        from homeassistant.exceptions import ServiceValidationError

        if not (isinstance(err, ServiceValidationError)
                and str(err) == f"Unknown active or pending job_id: {job_id}"):
            raise


async def async_system_notification(hass: Any, title: str, message: str, area_id: str) -> bool:
    """Final, built-in visual fallback when configured direct outputs fail."""
    if not delivery_allowed(hass):
        return False
    if not hass.services.has_service("persistent_notification", "create"):
        _LOGGER.warning("No Home Assistant persistent_notification.create action for fallback")
        return False
    try:
        await async_call_notification(hass,
            "persistent_notification", "create",
            {
                "title": title,
                "message": message,
                "notification_id": f"environment_manager_{area_id}",
            },
        )
    except NotificationDeliveryUnavailable:
        return False
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.warning("Home Assistant persistent notification fallback failed: %s", err)
        return False
    return True
