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
            value = node.value
            # A derived class can explicitly extend its mixin's policy.
            # Return its own literal additions for the source contract.
            if isinstance(value, ast.BinOp):
                assert isinstance(value.op, ast.BitOr)
                assert ast.unparse(value.left) == "EquipmentEntity._unrecorded_attributes"
                value = value.right
            assert isinstance(value, ast.Call)
            assert isinstance(value.func, ast.Name)
            assert value.func.id == "frozenset"
            return frozenset(ast.literal_eval(value.args[0]))
    raise AssertionError("Missing class-level Recorder policy")


class TestRecorderAttributePolicy(unittest.TestCase):
    def test_equipment_live_only_metadata(self):
        cls = source_class("equipment_entity.py", "EquipmentEntity")
        self.assertEqual(excluded_attributes(cls), {
            "controller_status",
            "configuration_help",
            "configuration_help_locales",
            "operating_mode_ui_labels",
            "operating_mode_ui_labels_locales",
            "operating_mode_label",
            "operating_mode_label_locales",
            "setting_label",
            "setting_label_locales",
            "option_labels",
            "option_labels_locales",
            "option_help_locales",
        })
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                      and n.name == "extra_state_attributes")
        # Metadata from scoped_metadata() and platform-specific help also
        # inherits the same policy. The original three keys originate here.
        for key in ("controller_status", "configuration_help", "configuration_help_locales"):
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

    def test_room_and_climate_live_only_policy(self):
        climate = source_class("climate.py", "ManagedClimate")
        overview = source_class("area_entities.py", "AreaOverview")
        self.assertEqual(excluded_attributes(climate), {"measurements", "humidity_demand"})
        self.assertEqual(excluded_attributes(overview), {"raw_inputs", "selected_inputs"})
        self.assertTrue(excluded_attributes(climate).isdisjoint({
            "measurement_values", "humidity_control_summary", "current_temperature",
            "current_humidity", "hvac_action", "overview_targets", "physical_source_state",
        }))
        self.assertTrue(excluded_attributes(overview).isdisjoint({"calculated", "assessment", "controller"}))
        for key in ("measurements", "humidity_demand", "measurement_values", "humidity_control_summary"):
            self.assertTrue(any(isinstance(n, ast.Constant) and n.value == key
                                for n in ast.walk(climate)), key)

    def test_compact_history_does_not_change_with_provenance_timestamps(self):
        from importlib.util import spec_from_file_location, module_from_spec
        spec = spec_from_file_location("recorder_attributes", ROOT / "recorder_attributes.py")
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        a = {"temperature": 20.5, "humidity": 55.0, "co2": None, "pm25": 10.0,
             "temperature_provenance": {"reported_at": 1, "source_reported_at": {"sensor.a": 1}}}
        b = {**a, "temperature_provenance": {"reported_at": 2, "source_reported_at": {"sensor.a": 2}}}
        self.assertEqual(module.compact_measurements(a), module.compact_measurements(b))
        self.assertEqual(module.compact_measurements(a), {"temperature": 20.5, "humidity": 55.0, "co2": None, "pm25": 10.0})
        self.assertNotEqual(module.compact_measurements(a), module.compact_measurements({**b, "pm25": 25.0}))
        demand = {"status": "mold_target_limited", "effective_humidity_target": 50,
                  "target_blocked_by_limits": True, "control_measurement": 70,
                  "humidity_entities": ["sensor.a"], "indoor_temperature_c": 20}
        self.assertEqual(module.compact_humidity_demand(demand),
                         {"status": "mold_target_limited", "effective_humidity_target": 50,
                          "target_blocked_by_limits": True, "control_measurement": 70})
        self.assertNotEqual(module.compact_humidity_demand(demand),
                            module.compact_humidity_demand({**demand, "target_blocked_by_limits": False}))
        self.assertEqual(module.compact_measurements({}), {})
        self.assertEqual(module.compact_humidity_demand({}), {})

    def test_controller_status_live_only_policy(self):
        cls = source_class("equipment_status.py", "ControllerStatusSensor")
        excluded = excluded_attributes(cls)
        self.assertEqual(excluded, {
            "native_target_attempt_budget",
            "readiness_remaining_seconds",
            "native_minimum_on_remaining_seconds",
            "native_minimum_off_remaining_seconds",
            "window_open_wait_remaining_seconds",
            "pid_pwm_next_window_seconds",
            "pid_pwm_phase_seconds",
            "pid_checkpoint_saved_at",
            "pid_performance_24h",
            "pid_learning_progress",
            "pid_learning_status",
            "pid_adaptive_status",
            "pid_review",
            "pid_passive_learning",
            "pid_fan_capacity_allocation",
            "pid_prepared_while_unpowered",
            "native_owned_power_elapsed_seconds",
            "native_startup_remaining_seconds",
            "native_resume_recovery",
            "upstream_on_elapsed_seconds",
            "upstream_off_elapsed_seconds",
            "upstream_minimum_on_remaining_seconds",
            "upstream_minimum_off_remaining_seconds",
            "upstream_idle_cooldown_remaining_seconds",
        })
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                      and n.name == "extra_state_attributes")
        for key in excluded:
            self.assertTrue(any(isinstance(n, ast.Constant) and n.value == key
                                for n in ast.walk(method)), key)
        self.assertTrue(excluded.isdisjoint({
            "status_code", "status_reason_code", "demand_percent",
            "pid_control_target", "pid_control_measurement",
            "pid_control_parameters", "pid_last_calibration",
            "physical_entity_states", "effective_preset",
        }))

    def test_configuration_attributes_ignore_controller_evaluation(self):
        # Run the actual production property with a small controller fixture.
        from types import SimpleNamespace
        cls = source_class("equipment_entity.py", "EquipmentEntity")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                      and n.name == "extra_state_attributes")
        ns = {
            "equipment_configuration_help": lambda key, locale, **kw: "help",
            "presentation_languages": lambda locale: ("en",),
        }
        exec(compile(ast.fix_missing_locations(ast.Module(
            body=[method], type_ignores=[])), "<production property>", "exec"), ns)
        attributes = ns["extra_state_attributes"].fget
        spec = SimpleNamespace(area_id="room", identifier="controller",
                               source_device_id="device", source_entities=("fan.native",))
        equipment = SimpleNamespace(statuses={"controller": {"phase": 1}})
        manager = SimpleNamespace(settings={"language": "en"}, equipment=equipment)
        entity = SimpleNamespace(_manager=manager, _spec=spec, _key="kp",
                                 _attr_entity_category="config")
        before = attributes(entity)
        equipment.statuses["controller"] = {"phase": 2}
        self.assertEqual(before, attributes(entity))
        self.assertNotIn("controller_status", before)
        self.assertIn("configuration_help", before)
        climate = SimpleNamespace(_manager=manager, _spec=spec, _key="climate")
        self.assertEqual(attributes(climate)["controller_status"], {"phase": 2})


def verify_ha_registration():
    """Exercise the actual HA base classes and Entity subclass contract."""
    from homeassistant.components.climate import ClimateEntity
    from homeassistant.components.number import NumberEntity
    from homeassistant.components.select import SelectEntity
    from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
    from homeassistant.components.switch import SwitchEntity
    from homeassistant.core import callback
    from homeassistant.helpers.entity import EntityCategory

    # Execute the production class definitions against HA itself, without
    # constructing controllers or importing unrelated hardware providers.
    namespace = {
        "__name__": __name__,
        "callback": callback,
        "SensorEntity": SensorEntity,
        "ClimateEntity": ClimateEntity,
        "UnitOfTemperature": __import__("homeassistant.const", fromlist=["UnitOfTemperature"]).UnitOfTemperature,
        "SensorDeviceClass": SensorDeviceClass,
        "EntityCategory": EntityCategory,
        "EQUIPMENT_SENSOR_STATUSES": {"controlling", "inactive"},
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
    status = load_class("equipment_status.py", "ControllerStatusSensor")
    climate = load_class("climate.py", "ManagedClimate")
    load_class("area_entities.py", "_AreaEntity")
    overview = load_class("area_entities.py", "AreaOverview")
    expected = excluded_attributes(source_class("equipment_entity.py", "EquipmentEntity"))
    for base in (ClimateEntity, NumberEntity, SelectEntity, SensorEntity, SwitchEntity):
        entity = type("RecorderPolicyFixture", (mixin, base), {})
        assert entity._Entity__combined_unrecorded_attributes == (
            base._entity_component_unrecorded_attributes | expected
        ), base
    status_policy = status._Entity__combined_unrecorded_attributes
    assert excluded_attributes(source_class("equipment_status.py", "ControllerStatusSensor")) <= status_policy
    assert "pid_control_parameters" not in status_policy
    assert "dashboard_revision" in recommendation._Entity__combined_unrecorded_attributes
    assert "recommendations" not in recommendation._Entity__combined_unrecorded_attributes
    assert (expected | {"measurements", "humidity_demand"}) <= climate._Entity__combined_unrecorded_attributes
    assert {"raw_inputs", "selected_inputs"} <= overview._Entity__combined_unrecorded_attributes
    assert "measurement_values" not in climate._Entity__combined_unrecorded_attributes
    assert "humidity_control_summary" not in climate._Entity__combined_unrecorded_attributes
    assert "calculated" not in overview._Entity__combined_unrecorded_attributes
    print("PASS: real Home Assistant entity Recorder policy inheritance")


if __name__ == "__main__":
    import sys
    if "--with-ha" in sys.argv:
        sys.argv.remove("--with-ha")
        verify_ha_registration()
    unittest.main()
