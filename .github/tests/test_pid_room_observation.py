"""Observation-only PID comparison: exact contact proof, separated evidence, opt-outs."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import importlib
import json
import runpy
import sys
import unittest
from types import SimpleNamespace as N
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
f = runpy.run_path(str(ROOT / ".github/tests/test_074b4_pid_adaptive_runtime.py"))
runtime_module, Runtime, SPEC, MODEL = (f[k] for k in ("production", "Runtime", "SPEC", "model"))
pkg = f["PACKAGE"]
room = importlib.import_module(pkg + ".pid_room_observation")
discovery = importlib.import_module(pkg + ".discovery")
text = importlib.import_module(pkg + ".pid_room_text")
f["fixture"]["fixture"]["fixture"]["base"]["extract"](
    ROOT / "custom_components/environment_manager/equipment_runtime.py",
    ("_pid_room_boundary",), runtime_module.__dict__)
Runtime._pid_room_boundary = runtime_module._pid_room_boundary

DOOR = "binary_sensor.interior"
WINDOW = "binary_sensor.window"
MEASUREMENTS = ("sensor.first", "sensor.second")


def timestamp(at):
    return datetime.fromtimestamp(at, timezone.utc)


class RoomComparisonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.runtime = Runtime(method="adaptive_suggest")
        r = self.runtime
        r._pid_room_comparisons = {}
        self.cfg = r.manager.entry.data["climate_rooms"][SPEC.area_id]
        self.cfg["door_sensors"] = [DOOR]
        r.manager.entry.options["room_sources"][SPEC.area_id]["windows"] = [WINDOW]
        for entity, kind in ((DOOR, "door"), (WINDOW, "window")):
            r.extra_states[entity] = N(entity_id=entity, domain="binary_sensor", state="off",
                attributes={"device_class": kind}, last_changed=timestamp(r.now-900))
            r.registry_rows[entity] = N(entity_id=entity, area_id=SPEC.area_id,
                id=entity+"-registered", platform="native", device_id=None)
        real_area = discovery.entity_area
        self.enterContext(patch.object(discovery, "entity_area", lambda hass, entity:
            r.registry_rows[entity].area_id if entity in (DOOR, WINDOW) else real_area(hass, entity)))
        self.enterContext(patch.object(discovery, "is_window_contact",
            lambda hass, state, **kw: state.attributes.get("device_class") in ("window", "door"),
            create=True))
        self.enterContext(patch.object(discovery, "_device_class",
            lambda hass, state: state.attributes.get("device_class"), create=True))

        def numeric(hass, entity, area, group, age):
            reading = hass.states.get(entity)
            return float(reading.state) if reading is not None else None
        self.enterContext(patch.object(f["sources"], "numeric", numeric))
        self.enterContext(patch.object(discovery, "supported_metric",
            lambda hass, state, **kw: state.metric, create=True))

    def changed(self, entity, state, *, age=0):
        self.runtime.extra_states[entity].state = state
        self.runtime.extra_states[entity].last_changed = timestamp(self.runtime.now-age)

    def condition(self):
        r = self.runtime
        return r._pid_room_boundary(SPEC, r.sample())[0]

    async def observe(self, count=1, *, old=None):
        r = self.runtime
        for _ in range(count):
            r.now += 60
            for index, entity in enumerate(MEASUREMENTS):
                age = 600 if index == old else 0
                r.extra_states[entity].last_reported = timestamp(r.now-age)
            sample = r.sample()
            self.assertTrue(sample["safe"], sample)
            self.assertTrue(sample["output_verified"], sample)
            await r._pid_adaptive_observe_sample(SPEC, r.cfg, sample)

    def comparison(self):
        return self.runtime._pid_adaptive_status(SPEC)["room_comparison"]

    async def test_real_runtime_separates_closed_and_open_without_gain_write(self):
        r = self.runtime
        initial_gains = {key: r.cfg[key] for key in ("kp", "ki", "kd")}
        self.assertEqual(self.condition(), "closed")
        await self.observe(8)
        self.assertEqual(self.comparison()["profiles"]["closed"]["samples"], 8)
        normal_context = r._pid_adaptive_observers[SPEC.identifier].context
        self.changed(DOOR, "on")
        self.assertEqual(self.condition(), "settling")
        await self.observe(2)
        self.assertNotIn("interior_open", self.comparison()["profiles"])
        r.now += 600
        await self.observe(8)
        response = self.comparison()
        self.assertEqual(response["condition"], "interior_open")
        self.assertEqual(response["profiles"]["closed"]["samples"], 8)
        self.assertEqual(response["profiles"]["interior_open"]["samples"], 8)
        self.assertEqual(r._pid_adaptive_observers[SPEC.identifier].context, normal_context)
        self.assertEqual({key: r.cfg[key] for key in initial_gains}, initial_gains)
        self.assertEqual(r.config_commits, [])
        self.assertNotIn("pid_passive_review", r.record)
        saved = deepcopy(r.record[room.STORE_KEY])
        self.assertNotIn("candidate", repr(saved))
        self.assertNotIn("points", repr(saved))
        r._pid_room_comparisons.clear()
        self.assertEqual(self.comparison()["profiles"]["interior_open"]["samples"], 8)
        self.assertNotIn("live", self.comparison()["profiles"]["interior_open"])

    async def test_external_unknown_unsettled_or_stale_mix_never_becomes_evidence(self):
        r = self.runtime
        await self.observe(1)
        self.changed(WINDOW, "on", age=500)
        await self.observe()
        self.assertEqual(self.condition(), "exterior_open")
        self.assertEqual(self.comparison()["profiles"], {})
        self.changed(WINDOW, "unavailable")
        self.assertEqual(self.condition(), "contact_unknown")
        self.changed(WINDOW, "off", age=180)
        r.extra_states[WINDOW].attributes["restored"] = True
        self.assertEqual(self.condition(), "contact_unknown")
        r.extra_states[WINDOW].attributes["restored"] = False
        self.changed(WINDOW, "off", age=0)
        self.assertEqual(self.condition(), "settling")
        r.now += 400
        await self.observe(old=0)
        self.assertEqual(self.comparison()["profiles"], {})
        await self.observe()
        self.assertEqual(self.comparison()["profiles"]["closed"]["samples"], 1)
        self.changed(WINDOW, "on")
        self.changed(WINDOW, "off")
        r.now += 400
        await self.observe()
        self.assertEqual(self.comparison()["profiles"]["closed"]["samples"], 1,
                         "A short opening between ticks must break continuity")

    async def test_configuration_preferences_are_independent_and_never_schedule_actuation(self):
        r = self.runtime
        initial = deepcopy(r.raw())
        await self.observe()
        await r.async_update(SPEC, {"pid_learn_room_closed": False})
        self.assertEqual(r.raw(), {**initial, "pid_learn_room_closed": False})
        await self.observe(8)
        self.assertEqual(self.comparison()["condition"], "disabled")
        self.assertEqual(self.comparison()["enabled"], ["interior_open"])
        self.assertEqual(self.comparison()["profiles"], {})
        self.changed(DOOR, "on", age=800)
        await self.observe()
        self.assertEqual(self.comparison()["profiles"]["interior_open"]["samples"], 1)
        await r.async_update(SPEC, {"pid_learn_interior_open": False})
        await self.observe()
        self.assertEqual(self.comparison()["enabled"], [])
        self.assertEqual(self.comparison()["profiles"], {})
        with self.assertRaises(Exception):
            await r.async_update(SPEC, {"pid_learn_room_closed": "off"})
        with self.assertRaises(Exception):
            await r.async_update(SPEC, {"pid_learn_room_closed": True}, operating_mode="heat")

    async def test_contact_change_during_fit_discards_only_comparison(self):
        r = self.runtime
        await self.observe()
        entered, finish = asyncio.Event(), asyncio.Event()

        async def executor(function, *args):
            entered.set()
            await finish.wait()
            return function(*args)

        r.hass.async_add_executor_job = executor
        observation = asyncio.create_task(self.observe())
        await asyncio.wait_for(entered.wait(), 2)
        self.changed(WINDOW, "on")
        finish.set()
        await observation
        self.assertEqual(self.comparison()["condition"], "exterior_open")
        self.assertFalse(self.comparison()["profiles"])
        self.assertEqual(len(r._pid_adaptive_observers[SPEC.identifier].points), 2)
        self.assertEqual(r.config_commits, [])

    async def test_disabled_during_fit_cannot_restore_shadow_results(self):
        r = self.runtime
        await self.observe(7)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def executor(function, *args):
            entered.set()
            await finish.wait()
            return function(*args)

        r.hass.async_add_executor_job = executor
        observation = asyncio.create_task(self.observe())
        await asyncio.wait_for(entered.wait(), 2)
        await r.async_update(SPEC, {"pid_learn_room_closed": False})
        finish.set()
        await observation
        self.assertEqual(self.comparison()["condition"], "disabled")
        self.assertNotIn(room.STORE_KEY, r.record)
        self.assertNotIn(SPEC.identifier, r._pid_room_comparisons)

    def test_exact_area_kind_and_required_contact_coverage(self):
        r = self.runtime
        self.changed(DOOR, "on", age=800)
        self.assertEqual(self.condition(), "interior_open")
        self.cfg["door_settings"] = {DOOR: {"kind": "exterior"}}
        self.assertEqual(self.condition(), "exterior_open")
        self.cfg["door_settings"] = {}
        r.registry_rows[DOOR].area_id = "other_room"
        self.assertEqual(self.condition(), "contact_unknown")
        r.registry_rows[DOOR].area_id = SPEC.area_id
        r.manager.entry.options["room_sources"][SPEC.area_id]["windows"] = []
        self.assertEqual(self.condition(), "contacts_required")

    def test_native_labels_and_help_are_localized(self):
        for path in (ROOT / "custom_components/environment_manager/translations").glob("*.json"):
            switches = json.loads(path.read_text())["entity"]["switch"]
            for key in text.FIELDS:
                self.assertEqual(switches["equipment_" + key]["name"], text.words(path.stem)[key])
                self.assertTrue(text.words(path.stem)["help"])


if __name__ == "__main__":
    unittest.main()
