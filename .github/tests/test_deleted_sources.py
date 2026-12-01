"""Regression coverage for exact, ownership-bound permanent source cleanup."""
from __future__ import annotations
import importlib
from pathlib import Path
import sys
import types
import unittest

package = types.ModuleType("hem_deleted_sources")
package.__path__ = [str(Path(__file__).resolve().parents[2] /
                        "custom_components/environment_manager")]
sys.modules[package.__name__] = package
cleanup = importlib.import_module(package.__name__ + ".removed_sources")


class RemovalTests(unittest.TestCase):
    def test_exact_removed_id_and_controller_not_similar_name(self):
        old = "climate.old"
        raw = {"climate_rooms": {"living": {
            "selected_devices": [old, "climate.old_replacement"],
            "device_settings": {old: {"control_mode": "pid"},
                                "climate.old_replacement": {"control_mode": "automatic"}},
            "away_entities": ["binary_sensor.home"]}},
            "equipment_controllers": {
                "retired": {"_native_authorization": {"sources": [[old, "registry_id"]]}},
                "new": {"_native_authorization": {"sources": [["climate.old_replacement", "new_id"]]}}}}
        result = cleanup.scrub_config(raw, {old}, {"retired"})
        self.assertEqual(result["climate_rooms"]["living"]["selected_devices"],
                         ["climate.old_replacement"])
        self.assertNotIn(old, result["climate_rooms"]["living"]["device_settings"])
        self.assertEqual(set(result["equipment_controllers"]), {"new"})
        self.assertIn(old, raw["climate_rooms"]["living"]["selected_devices"])

    def test_removed_occupancy_source_preserves_explicit_empty_selection(self):
        self.assertEqual(cleanup.scrub_config(
            {"occupancy_global": {"home_trackers": ["person.old"]}},
            {"person.old"}, set()), {"occupancy_global": {"home_trackers": []}})

    def test_retired_history_and_averages_removed_without_touching_other_rooms(self):
        data = {"controllers": {"controllers": [
            {"controller_id": "old", "source_entity_ids": ["climate.old"], "series": [{}]},
            {"controller_id": "new", "source_entity_ids": ["climate.new"], "series": [{}]}]},
            "averages": {"living": {"temperature": {
                "sources": ["sensor.deleted", "sensor.other"], "points": [{"v": 20}],
                "previous": [{"sources": ["sensor.new", "sensor.other"], "points": [{"v": 21}]}]}}},
            "daily": {"living|sensor.deleted": [1], "living|sensor.other": [2]},
            "areas": {"living": [{"radon_source": "sensor.deleted", "radon_bq_m3": 3,
                                  "temperature": 21}], "other": [{"temperature": 22}]}}
        result = cleanup.scrub_history(data, {"climate.old", "sensor.deleted"}, {"old"})
        self.assertEqual([r["controller_id"] for r in result["controllers"]["controllers"]], ["new"])
        self.assertEqual(result["averages"]["living"]["temperature"]["sources"], ["sensor.new", "sensor.other"])
        self.assertEqual(result["daily"], {"living|sensor.other": [2]})
        self.assertEqual(result["areas"]["living"], [{"temperature": 21}])
        self.assertEqual(result["areas"]["other"], data["areas"]["other"])

    def test_reused_entity_name_preserves_new_controller_identity(self):
        raw = {"controllers": {"controllers": [
            {"controller_id": "old", "source_entity_ids": ["climate.shared"], "series": [{}]},
            {"controller_id": "new", "source_entity_ids": ["climate.shared"], "series": [{}]}]}}
        result = cleanup.scrub_history(raw, set(), {"old"}, replaced={"climate.shared"})
        self.assertEqual([r["controller_id"] for r in result["controllers"]["controllers"]], ["new"])

    def test_pending_record_is_not_partially_retargeted(self):
        raw = {"records": {"old": {"pending": {"entity": "climate.old", "data": {"temperature": 30}}},
                           "new": {"pending": {"entity": "climate.new", "data": {"temperature": 20}}}}}
        result = cleanup.scrub_records(raw, {"old", "climate.old"})
        self.assertEqual(result["records"], {"new": raw["records"]["new"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
