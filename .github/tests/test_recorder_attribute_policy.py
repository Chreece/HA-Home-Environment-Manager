"""Regression checks for live-only Recorder metadata.

These source-contract checks intentionally do not require a running HA
instance. Integration-level verification must still compare the actual
recorded attributes and live dashboard payload on a Home Assistant host.
"""
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "custom_components" / "environment_manager"


def source_class(file_name, class_name):
    tree = ast.parse((ROOT / file_name).read_text(encoding="utf-8"))
    return next(node for node in tree.body
                if isinstance(node, ast.ClassDef) and node.name == class_name)


def excluded_attributes(cls):
    for node in cls.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "_unrecorded_attributes"
                for target in node.targets):
            assert isinstance(node.value, ast.Call)
            assert isinstance(node.value.func, ast.Name)
            assert node.value.func.id == "frozenset"
            return frozenset(ast.literal_eval(node.value.args[0]))
    raise AssertionError("Missing class-level Recorder policy")


class TestRecorderAttributePolicy(unittest.TestCase):
    def test_equipment_live_only_metadata(self):
        cls = source_class("equipment_entity.py", "EquipmentEntity")
        self.assertEqual(excluded_attributes(cls), {
            "controller_status", "configuration_help", "configuration_help_locales",
        })
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                      and n.name == "extra_state_attributes")
        for key in excluded_attributes(cls):
            self.assertTrue(any(isinstance(n, ast.Constant) and n.value == key
                                for n in ast.walk(method)), key)

    def test_recommendation_revision_not_recorded_but_remains_live(self):
        cls = source_class("sensor.py", "AirQualityRecommendation")
        self.assertEqual(excluded_attributes(cls), {"dashboard_revision"})
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                      and n.name == "extra_state_attributes")
        self.assertTrue(any(isinstance(n, ast.Constant) and n.value == "dashboard_revision"
                            for n in ast.walk(method)))

    def test_status_history_metrics_not_globally_excluded(self):
        cls = source_class("equipment_entity.py", "EquipmentEntity")
        self.assertTrue(excluded_attributes(cls).isdisjoint({
            "demand_percent", "pid_control_target", "pid_control_measurement",
            "current_temperature", "current_humidity", "hvac_action",
            "status_code", "physical_entity_states", "recommendations",
        }))


def verify_ha_registration():
    """Exercise the actual HA base classes and Entity subclass contract."""
    from homeassistant.components.climate import ClimateEntity
    from homeassistant.components.number import NumberEntity
    from homeassistant.components.select import SelectEntity
    from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
    from homeassistant.components.switch import SwitchEntity
    from homeassistant.core import callback

    # Execute the production class definitions against HA itself, without
    # constructing controllers or importing unrelated hardware providers.
    namespace = {
        "__name__": __name__,
        "callback": callback,
        "SensorEntity": SensorEntity,
        "SensorDeviceClass": SensorDeviceClass,
    }

    def load_class(file_name, class_name):
        node = source_class(file_name, class_name)
        module = ast.Module(body=[
            ast.ImportFrom(module="__future__",
                           names=[ast.alias(name="annotations")], level=0),
            node,
        ], type_ignores=[])
        exec(compile(ast.fix_missing_locations(module),
                     str(ROOT / file_name), "exec"), namespace)
        return namespace[class_name]

    mixin = load_class("equipment_entity.py", "EquipmentEntity")
    recommendation = load_class("sensor.py", "AirQualityRecommendation")
    expected = frozenset({
        "controller_status", "configuration_help", "configuration_help_locales",
    })
    for base in (ClimateEntity, NumberEntity, SelectEntity, SensorEntity, SwitchEntity):
        entity = type("RecorderPolicyFixture", (mixin, base), {})
        assert entity._Entity__combined_unrecorded_attributes == (
            base._entity_component_unrecorded_attributes | expected
        ), base
    assert "dashboard_revision" in recommendation._Entity__combined_unrecorded_attributes
    assert "recommendations" not in recommendation._Entity__combined_unrecorded_attributes
    print("PASS: real Home Assistant entity Recorder policy inheritance")


if __name__ == "__main__":
    import sys
    if "--with-ha" in sys.argv:
        sys.argv.remove("--with-ha")
        verify_ha_registration()
    unittest.main()
