"""B22: all fixed native selector choices have useful, localized explanations.

Audit from shipped production metadata and Home Assistant catalogs, not a
mocked list of settings. Dynamic source/vendor options are purpose-described
by their owning entity; they must never receive invented generic semantics.
"""
from __future__ import annotations

import ast
from importlib import import_module
import json
from pathlib import Path
import runpy
import sys
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "custom_components/environment_manager"
catalog = json.loads((SRC / "strings.json").read_text(encoding="utf-8"))
descriptions = runpy.run_path(str(SRC / "setting_option_explanations.py"))
option_help_locales = descriptions["option_help_locales"]
supported_languages = set(descriptions["SUPPORTED_LANGUAGE_TAGS"])

# One retired PID adaptation selector remains in legacy translations solely
# for compatibility; it is not exposed by the current device menus.
retired = {"equipment_pid_adaptation_mode"}
active = {
    key: tuple(values.get("state", {}))
    for key, values in catalog["entity"]["select"].items()
    if values.get("state") and key not in retired
}
assert len(active) >= 18, "Unexpected removal of fixed option catalog entries"

expected = {
    **active,
    "equipment_door_start_coordination": ("inherit", "observe", "conflicts", "shared"),
    "door_kind": ("interior", "fire", "exterior"),
    "door_coordination": ("observe", "conflicts", "shared"),
}
for key, options in expected.items():
    mapped = option_help_locales(key)
    assert set(mapped) == supported_languages, (key, set(mapped))
    for locale, descriptions_for_locale in mapped.items():
        assert set(descriptions_for_locale) == set(options), (locale, key, options)
        for value, explanation in descriptions_for_locale.items():
            assert isinstance(explanation, str) and explanation.strip(), (
                locale, key, value, explanation,
            )
            # Retain the original prose-length guard for its three languages.
            # CJK scripts can express the same explanation in fewer characters.
            if locale in {"en", "el", "de"}:
                assert len(explanation.strip()) >= 40, (locale, key, value, explanation)
            if locale != "en":
                assert explanation != mapped["en"][value], (locale, key, value)
            assert explanation.strip() != value, (locale, key, value)
            assert "<script" not in explanation.lower(), (locale, key, value)

# Audit the same field inventory used by the HEM settings menus. Dynamic
# selectors may not have entries in strings.json; the device reports options.
package = ModuleType("hem_help_coverage")
package.__path__ = [str(SRC)]
sys.modules[package.__name__] = package
equipment = import_module(package.__name__ + ".equipment_help")
settings = import_module(package.__name__ + ".settings_help")
door_policy = import_module(package.__name__ + ".equipment_door_policy")
text_catalog = import_module(package.__name__ + ".backend_text")
mode_catalog = import_module(package.__name__ + ".operating_mode_catalog")


def extract(path, nodes, namespace):
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


# Execute the production scoped and door help assembly without constructing HA
# entities, so this also runs in hardware-free and translation-only CI jobs.
mode_path = SRC / "equipment_mode_entities.py"
mode_nodes = ast.parse(mode_path.read_text(encoding="utf-8")).body
mode_help = extract(mode_path, [
    node for node in mode_nodes
    if isinstance(node, ast.FunctionDef) and node.name in {"target_field", "scoped_help"}
    or isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "TARGET_PROFILES"
], {"mode_locale": mode_catalog.mode_locale, "translated_text": text_catalog.translated_text})
door_path = SRC / "door_entities.py"
door_ast = ast.parse(door_path.read_text(encoding="utf-8"))
door_help = extract(door_path, [
    node for node in door_ast.body
    if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "WORDS"
    or isinstance(node, ast.Expr) and ast.unparse(node.value).startswith("WORDS[")
], {"complete_catalog": text_catalog.complete_catalog})["WORDS"]
door_key = next(node for node in ast.walk(door_ast)
    if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "help_key")
door_key_expr = compile(ast.Expression(door_key.value), str(door_path), "eval")

inventory = json.loads((ROOT / "docs/settings-inventory.json").read_text())["settings"]
undocumented = {
    locale: equipment.equipment_configuration_help("nonexistent_future_field", locale)
    for locale in supported_languages
}
missing = []
for field in inventory:
    key, kind = field["key"], field["kind"]
    if kind not in {"native_catalog", "dynamic_device", "dynamic_door", "dynamic_mode_target"}:
        continue
    if key in retired:
        continue
    is_equipment = key.startswith("equipment_")
    leaf = key.removeprefix("equipment_")
    if is_equipment and (leaf in {"door_closed_eco", "door_start_coordination"}):
        topic = "eco_help" if leaf == "door_closed_eco" else "coord_help"
        explain = lambda locale: door_policy.words(locale)[topic]
    elif kind == "dynamic_door":
        topic = eval(door_key_expr, {"self": SimpleNamespace(_key=key.removeprefix("door_"))})
        explain = lambda locale: door_help[locale][topic]
    elif kind == "dynamic_mode_target":
        explain = lambda locale: mode_help["scoped_help"](
            leaf, locale, equipment.equipment_configuration_help(leaf, locale))
    elif is_equipment:
        explain = lambda locale: equipment.equipment_configuration_help(leaf, locale)
    else:
        explain = lambda locale: settings.configuration_help(key, locale)
    english = explain("en")
    for locale in supported_languages:
        text = explain(locale)
        if not text or text == undocumented[locale] or locale != "en" and text == english:
            missing.append((key, locale))
assert not missing, (
    "Missing or generic native setting help",
    {key: sorted(locale for field, locale in missing if field == key)
     for key in sorted({k for k, _ in missing})},
)

# Check native setup and Options fields in every shipped language, not just
# English/Greek/German. A source text copied to another locale is a gap too.
base = json.loads((SRC / "translations/en.json").read_text(encoding="utf-8"))
files = sorted((SRC / "translations").glob("*.json"))
assert {file.stem for file in files} == supported_languages
for source in [SRC / "strings.json", *files]:
    translated = json.loads(source.read_text(encoding="utf-8"))
    for family in ("config", "options"):
        for step, fields in translated[family].get("step", {}).items():
            for key in fields.get("data", {}):
                text = fields.get("data_description", {}).get(key)
                assert isinstance(text, str) and text.strip(), (source, family, step, key)
                if source.stem not in {"strings", "en"}:
                    english = base[family]["step"][step]["data_description"][key]
                    assert text != english, (source, family, step, key)

# The real HA metadata bridge publishes locale-specific option help while
# retaining the existing server-value IDs and all native option validators.
for file, marker in (
    ("settings_help.py", '"option_help_locales"'),
    ("select.py", '"option_help_locales"'),
    ("door_entities.py", '"option_help_locales"'),
):
    assert marker in (SRC / file).read_text(encoding="utf-8"), file

door = runpy.run_path(str(SRC / "equipment_door_policy.py"))["WORDS"]
assert door["el"]["inherit"] == "Χρήση κανόνων κάθε πόρτας"
for locale, prefix in (("en", "What it does:"), ("el", "Τι κάνει:"), ("de", "Wirkung:")):
    for topic in ("eco_help", "coord_help"):
        assert prefix in door[locale][topic] and "\n\n" in door[locale][topic]

assert option_help_locales("nonexistent_future_field") == {}
print("PASS: complete fixed native choices in all 38 languages; legacy navigation, "
      "per-device door purpose, native setting help and translated form explanations")
