"""Identity and safe selection for room-specific adaptive PID gains."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
from math import isfinite

from .pid_adaptive_store import GAINS, METHODS
from .pid_room_observation import CONDITIONS, enabled_conditions

STORE_KEY = "pid_room_gain_profiles"
MAX_PROFILES = 12
HISTORY_SECONDS = 7 * 86400


def _number(value):
    return type(value) in (float, int) and isfinite(value)


def scope(cfg, sample, evidence):
    """Reuse a completed profile only for the same room and opening pattern.

    Each transition timestamp is checked separately at the proof boundary;
    retaining it in the lookup key would prevent reuse after closing a door.
    """
    if cfg.get("pid_calibration_method") not in ("adaptive_auto", "adaptive_suggest"):
        return None
    condition, inventory, positions, settled_at = evidence
    if condition not in CONDITIONS or condition not in enabled_conditions(cfg):
        return None
    feedback = sample.get("feedback") or {}
    contributors = feedback.get("contributor_ids", ())
    reports = feedback.get("source_reported_at") or {}
    if (not inventory or not positions or not _number(settled_at)
            or not contributors or not isinstance(reports, dict)
            or not all(_number(reports.get(source)) and reports[source] >= settled_at
                       for source in contributors)):
        return None
    context = json.loads(sample["context"])
    context["room_condition"] = condition
    context["room_contacts"] = [inventory, [(entity, is_open) for entity, (is_open, _) in positions]]
    context["room_base_gains"] = [cfg[gain] for gain in GAINS]
    context = json.dumps(context, separators=(",", ":"), sort_keys=True, allow_nan=False)
    return {"condition": condition, "context": context,
            "key": sha256(context.encode()).hexdigest(), "continuity": positions}


def _acceptable(gains, baseline):
    return (isinstance(gains, dict) and len(gains) == len(GAINS)
            and all(_number(gains.get(k)) and 0 <= gains[k]
                    and abs(gains[k]-baseline[k]) <= abs(baseline[k]) * .200000001
                    for k in GAINS)
            and gains["kd"] == baseline["kd"])


def load_profile(record, selection, baseline, now):
    if selection is None:
        return None
    bank = record.get(STORE_KEY)
    item = bank.get(selection["key"]) if isinstance(bank, dict) else None
    if (not isinstance(item, dict) or item.get("context") != selection["context"]
            or not _number(item.get("at")) or not 0 <= now-item["at"] <= HISTORY_SECONDS
            or not _acceptable(item.get("gains"), baseline)):
        return None
    receipt = item.get("receipt")
    if (not isinstance(receipt, dict) or receipt.get("context") != selection["context"]
            or receipt.get("method") not in METHODS or receipt.get("at") != item["at"]
            or receipt.get("applied_gains") != item["gains"]):
        return None
    return item


def remember(record, selection, baseline, receipt, now):
    """Store a bounded, evidence-authorized update; never change baseline cfg."""
    gains = receipt.get("applied_gains")
    if (selection is None or receipt.get("context") != selection["context"]
            or receipt.get("method") not in METHODS or receipt.get("at") != now
            or not _acceptable(gains, baseline)):
        return False
    stored = record.get(STORE_KEY)
    bank = {key: value for key, value in (stored.items() if isinstance(stored, dict) else ())
            if isinstance(value, dict) and _number(value.get("at"))
            and 0 <= now-value["at"] <= HISTORY_SECONDS}
    bank[selection["key"]] = {"context": selection["context"], "at": now,
                               "gains": dict(gains), "receipt": deepcopy(receipt)}
    ranked = sorted(bank, key=lambda key: bank[key]["at"], reverse=True)
    record[STORE_KEY] = {key: bank[key] for key in ranked[:MAX_PROFILES]}
    return True


def proof_settings(cfg, sample):
    """The gains being evaluated may differ from the saved baseline."""
    if not sample or not sample.get("room_scope"):
        return cfg
    return {**cfg, **sample["gains"],
            "pid_last_calibration": sample.get("room_receipt")}


def transition(previous, memory, anchor, gains, *, now, target, increasing,
               sample_seconds, binary, verified_off, transfer):
    """Switch inside an existing phase only at a safe output boundary."""
    if previous is None or memory is None:
        return (previous, memory, anchor) if not binary or verified_off else None
    wanted = tuple(gains[key] for key in GAINS)
    if previous[6:9] == wanted:
        return previous, memory, anchor
    if binary and not verified_off:
        return None
    if not _number(getattr(memory, "stamp", None)) or not 0 <= now-memory.stamp <= max(1800, 3*sample_seconds):
        return None
    moved = transfer(memory, target, increasing=increasing, **gains)
    if moved is None:
        return None
    return (*previous[:6], *wanted, *previous[9:]), moved, anchor
