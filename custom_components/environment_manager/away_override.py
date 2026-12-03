"""Explicit whole-home Away rules, independent of presence and HA imports."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

AWAY_OVERRIDE_FIELDS = {"away_when_on": "on", "away_when_off": "off"}
AWAY_OVERRIDE_REASON = "configured_away_override"


def away_override_entities(settings: Mapping, key: str) -> list[str]:
    """Return only explicit entity IDs; malformed options never imply Away."""
    configured = settings.get(key)
    if not isinstance(configured, list):
        return []
    return list(dict.fromkeys(entity for entity in configured
                              if isinstance(entity, str) and "." in entity))


def matching_away_overrides(hass: Any, settings: Mapping) -> list[str]:
    """Live exact-state OR across both lists. Unknown is never OFF."""
    matched = []
    for key, expected in AWAY_OVERRIDE_FIELDS.items():
        for entity in away_override_entities(settings, key):
            state = hass.states.get(entity)
            if (getattr(state, "state", None) == expected
                    and not (getattr(state, "attributes", {}) or {}).get("restored")):
                matched.append(entity)
    return list(dict.fromkeys(matched))
