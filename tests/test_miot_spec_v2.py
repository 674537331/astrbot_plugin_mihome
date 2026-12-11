"""Regression tests for the staged MIoT v2 adapter (offline fixtures)."""
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("miot_v2_adapter", ROOT / "_miot_spec_v2.py")
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
URN = "urn:miot-spec-v2:device:light:0000A001:yeelink-lamp4:1"
ALT = URN + ":vendor"


def member(kind, name, iid, type_id="00000001", **extra):
    return {"type": f"urn:miot-spec-v2:{kind}:{name}:{type_id}:1", "iid": iid,
            "description": name, **extra}


def fixture():
    return {"type": URN, "description": "Light", "services": [
        member("service", "device-information", 1),
        member("service", "light", 2, properties=[
            member("property", "on", 1, "00000006", format="bool", access=["read", "write"]),
            member("property", "brightness", 2, format="uint8", access=["read", "write"],
                   unit="percentage", **{"value-range": [1, 100, 1]}),
        ], actions=[member("action", "toggle", 1, **{"in": [], "out": []})]),
        member("service", "indicator-light", 3, properties=[
            member("property", "on", 1, "00000006", format="bool", access=["read", "write"]),
        ]),
    ]}


class MiotV2Tests(unittest.TestCase):
    def test_cache_identity_and_path_safety(self):
        self.assertNotEqual(adapter.cache_filename(URN), adapter.cache_filename(ALT))
        self.assertEqual(adapter.device_type(ALT), "light")
        for invalid in ("", None, "../auth.json", URN + "/../auth"):
            with self.assertRaises(adapter.SpecError):
                adapter.cache_filename(invalid)

    def test_exact_response_identity_required(self):
        with self.assertRaises(adapter.SpecError):
            adapter.normalize_spec(ALT, fixture())
        document = fixture()
        document.pop("type")
        with self.assertRaises(adapter.SpecError):
            adapter.normalize_spec(URN, document)

    def test_unit_range_and_action_signature_preserved(self):
        result = adapter.normalize_spec(URN, fixture())
        self.assertEqual(result["version"], adapter.SPEC_VERSION)
        props = {row["name"]: row for row in result["properties"]}
        self.assertEqual(props["brightness"]["unit"], "percentage")
        self.assertEqual(props["brightness"]["range"], [1, 100, 1])
        self.assertEqual(props["brightness"]["type"], "uint")
        self.assertEqual(result["actions"][0]["in"], [])

    def test_duplicate_name_fails_closed(self):
        rows = adapter.normalize_spec(URN, fixture())["properties"]
        with self.assertRaises(adapter.SpecError):
            adapter.resolve_member(rows, "on")
        self.assertEqual(adapter.resolve_member(rows, "indicator_light_on")["method"],
                         {"siid": 3, "piid": 1})
        self.assertEqual(adapter.resolve_member(rows, "on", expected_method={"siid": 2, "piid": 1})["name"],
                         "on-2")
        with self.assertRaises(adapter.SpecError):
            adapter.resolve_member(rows, "on", expected_method={"siid": 4, "piid": 1})

    def test_service_qualified_aliases_do_not_restore_ambiguous_bare_name(self):
        rows = adapter.normalize_spec(URN, fixture())["properties"]
        aliases = adapter.service_qualified_aliases(rows)
        self.assertEqual(aliases["light-on"], "on-2")
        self.assertEqual(aliases["indicator-light-on"], "on-3")
        self.assertNotIn("on", aliases)

    def test_power_shortcut_requires_one_standard_main_service(self):
        document = fixture()
        def primary():
            rows = adapter.normalize_spec(URN, document)["properties"]
            return adapter.primary_power_property("yeelink.light.lamp4", URN, rows)

        self.assertEqual(primary(), "on-2")
        document["services"][2]["type"] = document["services"][1]["type"]
        self.assertIsNone(primary())
        document["services"].pop(1)
        document["services"][1]["type"] = "urn:miot-spec-v2:service:indicator-light:00007803:1"
        self.assertIsNone(primary())

    def test_new_revision_reuses_only_verified_legacy_binding(self):
        fixture_path = ROOT / "tests" / "fixtures" / "miot-v2" / "cuco-plug-v3.json"
        document = json.loads(fixture_path.read_bytes())
        urn = document["type"] = "urn:miot-spec-v2:device:outlet:0000A002:cuco-v3:3:variant"
        rows = adapter.normalize_spec(urn, document)["properties"]
        self.assertEqual(adapter.verified_legacy_properties("cuco.plug.v3", urn, rows), {"on": "on-2"})
        wrong_family = urn.replace("cuco-v3", "cuco-other")
        self.assertEqual(adapter.verified_legacy_properties("cuco.plug.v3", wrong_family, rows), {"on": None})
        for key, value in (("method", {"siid": 2, "piid": 17}), ("rw", "r"), ("format", "uint8")):
            with self.subTest(changed=key):
                changed = [{**row, key: value} if row["name"] == "on-2" else row for row in rows]
                self.assertIsNone(adapter.primary_power_property("cuco.plug.v3", urn, changed))

    def test_duplicate_ids_are_rejected(self):
        document = fixture()
        document["services"][1]["properties"][1]["iid"] = 1
        with self.assertRaises(adapter.SpecError):
            adapter.normalize_spec(URN, document)

    def test_invalid_member_ids_are_rejected(self):
        document = fixture()
        document["services"][1]["properties"][0]["iid"] = True
        with self.assertRaises(adapter.SpecError):
            adapter.normalize_spec(URN, document)

    def test_enum_translation_and_readonly(self):
        document = fixture()
        prop = document["services"][1]["properties"][1]
        prop["access"] = ["read", "notify"]
        prop["value-list"] = [{"value": 1, "description": "Low", "comment": "低"}]
        prop["comment"] = "亮度"
        result = adapter.normalize_spec(URN, document)
        row = adapter.resolve_member(result["properties"], "brightness")
        self.assertEqual(row["rw"], "r")
        self.assertEqual(row["description"], "brightness / 亮度")
        self.assertEqual(row["value-list"][0]["desc_zh_cn"], "低")

    def test_malformed_range_and_unit_are_rejected(self):
        for key, value in (("value-range", [1, 100, float("nan")]), ("value-range", "1-100"),
                           ("unit", {"text": "percentage"})):
            document = fixture()
            document["services"][1]["properties"][1][key] = value
            with self.subTest(key=key), self.assertRaises(adapter.SpecError):
                adapter.normalize_spec(URN, document)
