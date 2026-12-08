"""Use HA's real child-device area semantics for controller supply relays."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.helpers import device_registry as dr, entity_registry as er

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from custom_components.environment_manager import device_faults, discovery
from custom_components.environment_manager import equipment_power_switch as power


RELAY = "switch.channel_3"
NATIVE = "climate.dehumidifier"
BUCKET = "binary_sensor.bucket_full"


class ChildDeviceSupplyArea(unittest.TestCase):
    def setUp(self):
        self.parent = dr.DeviceEntry("integration", id="strip", area_id="guest")
        self.child = dr.ChildDeviceEntry("integration", id="channel3", parent_device_id="strip")
        self.devices = {
            "strip": self.parent,
            "channel3": self.child,
            "appliance": dr.DeviceEntry("integration", id="appliance", area_id="guest"),
        }
        self.relay = N(entity_id=RELAY, device_id="channel3", area_id=None,
                       id="stable-channel-registry-id", platform="zha")
        self.entities = {
            RELAY: self.relay,
            NATIVE: N(entity_id=NATIVE, device_id="appliance", area_id=None,
                      platform="esphome"),
            BUCKET: N(entity_id=BUCKET, device_id="appliance", area_id=None,
                      platform="esphome"),
        }
        self.enterContext(patch.object(dr, "async_get", return_value=N(
            async_get=self.lookup_device,
        )))
        self.enterContext(patch.object(er, "async_get", return_value=N(
            async_get=self.entities.get, entities=self.entities,
        )))
        self.states = {
            RELAY: N(state="off", attributes={}),
            NATIVE: N(state="unavailable", attributes={}),
            BUCKET: N(state="unavailable", attributes={"device_class": "problem"}),
        }
        self.hass = N(states=self.states)
        self.spec = N(identifier="ccdf", area_id="guest",
                      source_device_id="appliance", source_entities=(NATIVE,))
        self.manager = N(hass=self.hass, entry=N(entry_id="hem"), settings={})

    def lookup_device(self, device_id, *, include_child_devices=True):
        device = self.devices.get(device_id)
        if not include_child_devices and isinstance(device, dr.ChildDeviceEntry):
            return None
        return device

    def test_inherited_area_keeps_saved_identity_and_offers_new_choice(self):
        identity = {"entity": RELAY, "registry_id": self.relay.id,
                    "device_id": self.child.id, "area": "guest"}
        self.assertEqual(discovery.entity_area(self.hass, RELAY), "guest")
        with patch.object(power.model, "settings", return_value={}):
            self.assertIn(RELAY, power.supply_options(self.manager, self.spec))
        self.assertEqual(power.permitted_supply(self.manager, self.spec, RELAY, identity),
                         identity)
        self.assertIsNone(power.permitted_supply(
            self.manager, self.spec, RELAY, {**identity, "registry_id": "old"}
        ))
        self.manager.settings[power.model.SETTINGS] = {
            "another_controller": {"power_switch_entity": RELAY}
        }
        self.assertIsNone(power.permitted_supply(self.manager, self.spec, RELAY, identity))

    def _migration_case(self):
        relay = {
            "entity": RELAY, "identity": {
                "entity": RELAY, "registry_id": self.relay.id,
                "device_id": self.parent.id, "area": "guest",
            },
            "off_at": 200, "off_min_seconds": 700, "owned": False,
        }
        record = {"upstream": relay}
        runtime = N(
            manager=self.manager, hass=self.hass, clock=lambda: 1000,
            _record=lambda _spec: record, _current_spec=Mock(return_value=True),
            _status=Mock(), _save=AsyncMock(),
        )
        return runtime, record, relay

    def test_verified_off_parent_to_child_migration_is_durable_without_dispatch(self):
        runtime, _record, relay = self._migration_case()
        with (
            patch.object(power.model, "settings", return_value={"power_switch_entity": RELAY}),
            patch.object(power, "_send", new_callable=AsyncMock) as send,
        ):
            self.assertTrue(asyncio.run(power.before_tick(runtime, self.spec)))
        send.assert_not_awaited()
        runtime._save.assert_awaited_once()
        runtime._status.assert_called_once_with(self.spec, "awaiting_evaluation")
        self.assertEqual(relay["identity"]["device_id"], self.child.id)
        self.assertEqual(relay["off_at"], 1000)
        self.assertEqual(relay["off_min_seconds"], 700)
        self.assertFalse(relay["owned"])
        self.assertEqual(power.permitted_supply(self.manager, self.spec, RELAY, relay["identity"]),
                         relay["identity"])

    def test_migration_retains_safety_guards(self):
        for case in ("different_registry", "unrelated_parent", "owned", "pending",
                     "paused", "native_pending", "restored", "live_on",
                     "claimed", "native_moved", "different_room"):
            with self.subTest(case=case):
                runtime, record, relay = self._migration_case()
                observed = N(state="off", attributes={})
                self.manager.settings.clear()
                if case == "different_registry":
                    relay["identity"]["registry_id"] = "replacement"
                elif case == "unrelated_parent":
                    relay["identity"]["device_id"] = "other_device"
                elif case in ("owned", "pending", "paused"):
                    relay[case] = True
                elif case == "native_pending":
                    record["pending"] = True
                elif case == "restored":
                    observed.attributes["restored"] = True
                elif case == "live_on":
                    observed.state = "on"
                elif case == "claimed":
                    self.manager.settings[power.model.SETTINGS] = {
                        "other": {"power_switch_entity": RELAY},
                    }
                elif case == "native_moved":
                    runtime._current_spec.return_value = False
                elif case == "different_room":
                    relay["identity"]["area"] = "other_room"
                self.states[RELAY] = observed
                with (
                    patch.object(power.model, "settings", return_value={"power_switch_entity": RELAY}),
                    patch.object(power, "_send", new_callable=AsyncMock) as send,
                ):
                    self.assertTrue(asyncio.run(power.before_tick(runtime, self.spec)))
                send.assert_not_awaited()
                runtime._save.assert_not_called()
                runtime._status.assert_called_once_with(
                    self.spec, "paused", reason="upstream_switch_identity_or_room_invalid",
                )

    def test_overrides_and_parent_move_keep_same_room_guard(self):
        self.devices["channel3"] = dr.ChildDeviceEntry(
            "integration", id="channel3", parent_device_id="strip", area_id="kitchen",
        )
        self.assertIsNone(power.relay_identity(self.hass, self.spec, RELAY))
        self.relay.area_id = "guest"
        self.assertIsNotNone(power.relay_identity(self.hass, self.spec, RELAY))
        self.relay.area_id = None
        self.devices["channel3"] = self.child
        self.devices["strip"] = dr.DeviceEntry("integration", id="strip", area_id="kitchen")
        self.assertIsNone(power.relay_identity(self.hass, self.spec, RELAY))
        del self.devices["strip"]
        self.assertIsNone(power.relay_identity(self.hass, self.spec, RELAY))

    def test_via_device_does_not_inherit_hub_area(self):
        self.devices["channel3"] = dr.DeviceEntry("integration", id="channel3", via_device_id="strip")
        self.assertIsNone(power.relay_identity(self.hass, self.spec, RELAY))

    def test_verified_off_inherited_supply_explains_missing_bucket_reading(self):
        monitor = device_faults.NativeDeviceFaultMonitor(self.manager)
        monitor._native_ids[self.spec.identifier] = (BUCKET,)
        with patch.object(power.model, "settings", return_value={"power_switch_entity": RELAY}):
            monitor._refresh_spec(self.spec, baseline=True)
            self.assertEqual(monitor.details(self.spec)["status"], "expected_power_off")
            self.states[RELAY].attributes["restored"] = True
            monitor._refresh_spec(self.spec, baseline=True)
            self.assertEqual(monitor.details(self.spec)["status"], "unavailable")
            self.states[RELAY] = N(state="on", attributes={})
            monitor._refresh_spec(self.spec, baseline=True)
            self.assertEqual(monitor.details(self.spec)["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
