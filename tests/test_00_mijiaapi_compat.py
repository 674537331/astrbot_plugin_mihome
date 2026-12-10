import importlib
import inspect
import json
import re
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class MijiaAPI500CompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # unittest discovery 会先导入其他使用桩模块的测试文件；这里重新加载
        # 测试环境真正安装的 mijiaAPI，以验证 requirements 中的公开契约。
        for name in list(sys.modules):
            if name == "mijiaAPI" or name.startswith("mijiaAPI."):
                sys.modules.pop(name, None)
        importlib.invalidate_caches()
        try:
            from mijiaAPI import mijiaAPI, mijiaDevice, get_device_info
            from mijiaAPI.devices import DevProp
            from mijiaAPI.version import version
        except ImportError as exc:
            raise unittest.SkipTest(
                f"当前测试环境未安装 mijiaAPI：{exc}"
            ) from exc
        cls.get_device_info = staticmethod(get_device_info)
        cls.api_class = mijiaAPI
        cls.device_class = mijiaDevice
        cls.dev_prop_class = DevProp
        cls.version = version

    def test_installed_version_matches_pinned_requirement(self):
        requirement = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        pinned = re.search(r"(?m)^mijiaAPI==([0-9.]+)$", requirement)
        self.assertIsNotNone(pinned)
        self.assertEqual(self.version, pinned.group(1))

    def test_public_signatures_used_by_plugin_are_available(self):
        self.assertIn(
            "home_id",
            inspect.signature(self.api_class.get_devices_list).parameters,
        )
        self.assertIn(
            "home_id",
            inspect.signature(self.api_class.get_scenes_list).parameters,
        )
        scene_parameters = inspect.signature(self.api_class.run_scene).parameters
        self.assertIn("scene_id", scene_parameters)
        self.assertIn("home_id", scene_parameters)
        self.assertIn(
            "value",
            inspect.signature(self.device_class.run_action).parameters,
        )

    def test_v5_requires_spec_type_and_supports_statistics(self):
        self.assertIn("spec_type", inspect.signature(self.get_device_info).parameters)
        self.assertIn("cache_path", inspect.signature(self.get_device_info).parameters)
        self.assertTrue(callable(getattr(self.api_class, "get_statistics", None)))

    def test_pinned_qr_login_hooks_are_available(self):
        for method_name in (
            "_get_qr_login_data",
            "_complete_qr_login",
        ):
            self.assertTrue(
                callable(getattr(self.api_class, method_name, None)),
                f"mijiaAPI 缺少登录接口 {method_name}",
            )

    def test_pinned_refresh_hooks_match_the_plugin_adapter(self):
        for name, parameters in {
            "_init_session": ("self",),
            "_get_location": ("self",),
            "_save_auth_data": ("self",),
            "_handle_ret": ("self", "fetch_ret", "verify_code"),
        }.items():
            with self.subTest(hook=name):
                self.assertEqual(tuple(inspect.signature(getattr(self.api_class, name)).parameters), parameters)

    def test_business_requests_do_not_start_qr_login(self):
        client_source = (ROOT / "mihome_client.py").read_text(encoding="utf-8")
        self.assertNotIn("self.api.login(", client_source)
        self.assertNotIn('getattr(self.api, "device_list"', client_source)
        self.assertNotRegex(
            client_source,
            r"wait_for\(\s*asyncio\.to_thread",
        )

    def test_current_rw_shape_is_supported(self):
        prop = self.dev_prop_class(
            {
                "name": "on",
                "description": "开关",
                "type": "bool",
                "rw": "rw",
                "range": [],
                "unit": "none",
                "method": {"siid": 2, "piid": 1},
            }
        )
        self.assertEqual(prop.rw, "rw")

    def test_issue20_fixture_parses_with_real_pinned_dependency(self):
        spec = json.loads((ROOT / "tests/fixtures/cuco_plug_v3_spec.json").read_text(encoding="utf-8"))
        properties = {prop["name"]: self.dev_prop_class(prop) for prop in spec["properties"]}
        self.assertEqual(properties["on"].method, {"siid": 2, "piid": 1})
        self.assertEqual(properties["electric-power"].rw, "r")
        self.assertEqual(properties["power-consumption"].method, {"siid": 11, "piid": 1})


if __name__ == "__main__":
    unittest.main()
