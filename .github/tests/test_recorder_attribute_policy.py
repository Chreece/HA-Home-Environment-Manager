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


if __name__ == "__main__":
    unittest.main()
