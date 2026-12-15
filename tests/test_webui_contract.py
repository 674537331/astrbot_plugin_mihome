import base64
import asyncio
import ast
import contextlib
import importlib.util
import io
import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
WEB_API_PATH = ROOT / "web_api.py"
MAIN_PATH = ROOT / "main.py"
METADATA_PATH = ROOT / "metadata.yaml"
CHANGELOG_PATH = ROOT / "CHANGELOG.md"
PAGE_DIR = ROOT / "pages" / "mihome"


class _Logger:
    def __getattr__(self, _name):
        return lambda *_args, **_kwargs: None


class _Request:
    query = {}

    async def json(self, default=None):
        return default


def load_web_api_module():
    package_name = "_mihome_webui_test_package"
    package = types.ModuleType(package_name)
    package.__path__ = [str(ROOT)]
    sys.modules[package_name] = package

    profiles_name = f"{package_name}.device_profiles"
    profiles_spec = importlib.util.spec_from_file_location(
        profiles_name,
        ROOT / "device_profiles.py",
    )
    profiles = importlib.util.module_from_spec(profiles_spec)
    sys.modules[profiles_name] = profiles
    profiles_spec.loader.exec_module(profiles)

    client_module = types.ModuleType(f"{package_name}.mihome_client")

    class MiHomeAuthError(Exception):
        pass

    class MiHomeClientError(Exception):
        pass

    class MiHomeControlError(MiHomeClientError):
        pass

    client_module.MiHomeAuthError = MiHomeAuthError
    client_module.MiHomeClientError = MiHomeClientError
    client_module.MiHomeControlError = MiHomeControlError
    client_module.MiHomeCredentialStorageError = type("MiHomeCredentialStorageError", (MiHomeClientError,), {})
    client_module.MiHomeSpecError = type("MiHomeSpecError", (MiHomeClientError,), {})
    client_module.ControlOutcome = __import__("enum").StrEnum("ControlOutcome", {"CONFIRMED": "cloud_confirmed"})
    sys.modules[client_module.__name__] = client_module

    astrbot = types.ModuleType("astrbot")
    astrbot_api = types.ModuleType("astrbot.api")
    astrbot_web = types.ModuleType("astrbot.api.web")
    astrbot_api.logger = _Logger()
    astrbot_web.request = _Request()
    astrbot_web.json_response = lambda payload, status_code=200: {
        "payload": payload,
        "status_code": status_code,
    }
    astrbot.api = astrbot_api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = astrbot_api
    sys.modules["astrbot.api.web"] = astrbot_web

    module_name = f"{package_name}.web_api"
    spec = importlib.util.spec_from_file_location(module_name, WEB_API_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def load_mihome_client_module():
    package_name = "_mihome_client_test_package"
    package = types.ModuleType(package_name)
    package.__path__ = [str(ROOT)]
    sys.modules[package_name] = package

    data_module = types.ModuleType(f"{package_name}.data_manager")
    data_module.MiHomeDataManager = type("MiHomeDataManager", (), {})
    sys.modules[data_module.__name__] = data_module

    mijia_module = types.ModuleType("mijiaAPI")
    mijia_module.mijiaAPI = type("mijiaAPI", (), {})
    mijia_module.mijiaDevice = type("mijiaDevice", (), {})
    for name in (
        "LoginError",
        "DeviceNotFoundError",
        "DeviceSetError",
        "DeviceGetError",
        "DeviceActionError",
        "APIError",
    ):
        setattr(mijia_module, name, type(name, (Exception,), {}))
    sys.modules["mijiaAPI"] = mijia_module
    devices_module = types.ModuleType("mijiaAPI.devices")
    devices_module.DevAction = type("DevAction", (), {})
    devices_module.DevProp = type("DevProp", (), {})
    sys.modules["mijiaAPI.devices"] = devices_module

    module_name = f"{package_name}.mihome_client"
    spec = importlib.util.spec_from_file_location(
        module_name,
        ROOT / "mihome_client.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def load_login_worker_module():
    module_name = "_mihome_login_worker_test"
    spec = importlib.util.spec_from_file_location(
        module_name,
        ROOT / "_login_worker.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class _Config(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.save_count = 0

    def save_config(self):
        self.save_count += 1


class _FailingConfig(_Config):
    def save_config(self):
        self.save_count += 1
        raise RuntimeError("simulated persistence failure")


class _DataManager:
    def __init__(self, state=None):
        self.state = state or {}
        self.load_count = 0

    def load_state(self):
        self.load_count += 1
        return dict(self.state)


class _Client:
    account = "a" * 64

    def account_fingerprint(self):
        return self.account

    async def get_login_status(self, state=None):
        state = state or {}
        return {
            "auth_exists": bool(state.get("auth_exists", False)),
            "last_login_at": state.get("last_login_at", ""),
            "last_login_error": state.get("last_login_error", ""),
            "scene_cache_updated_at": state.get(
                "scene_cache_updated_at",
                "",
            ),
        }

    async def terminate(self):
        return None


class WebAPIBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = load_web_api_module()
        cls.client_module = load_mihome_client_module()

    def build_api(self, config=None, state=None):
        plugin = types.SimpleNamespace(
            config=_Config(config or {}),
            data_manager=_DataManager(state),
            client=_Client(),
        )
        return self.web.MiHomeWebAPI(plugin), plugin

    def set_request_payload(self, payload):
        async def read_json(default=None):
            return payload if payload is not None else default

        self.web.request.json = read_json

    def mapping_revision(self, api):
        return api._config_revision(self.web._MAPPING_REVISION_KEYS)

    def tool_revision(self, api):
        return api._config_revision(self.web._TOOL_REVISION_KEYS)

    def test_route_surface_is_management_only(self):
        api, _plugin = self.build_api()
        registered = []

        class Context:
            def register_web_api(
                self,
                path,
                handler,
                methods,
                description,
            ):
                registered.append((path, tuple(methods), description, handler))

        api.register_routes(Context())
        route_methods = {
            (path.removeprefix("/astrbot_plugin_mihome/"), methods[0])
            for path, methods, _description, _handler in registered
        }
        self.assertEqual(
            route_methods,
            {
                ("activity", "GET"),
                ("activity/check", "POST"),
                ("status", "GET"),
                ("auth/start", "POST"),
                ("auth/status", "GET"),
                ("auth/logout", "POST"),
                ("devices", "GET"),
                ("devices/sync", "POST"),
                ("devices/mappings", "POST"),
                ("devices/status", "GET"),
                ("devices/spec", "GET"),
                ("devices/spec/refresh", "POST"),
                ("devices/snapshot", "GET"),
                ("devices/statistics", "GET"),
                ("devices/speaker/settings", "GET"),
                ("devices/speaker/settings", "POST"),
                ("devices/speaker/broadcast", "POST"),
                ("devices/camera/stream", "POST"),
                ("scenes", "GET"),
                ("scenes/sync", "POST"),
                ("tools", "GET"),
                ("tools", "POST"),
                ("diagnostics", "GET"),
                ("diagnostics/check", "POST"),
            },
        )
        route_text = "\n".join(path for path, *_rest in registered).lower()
        for forbidden in ("control", "execute", "run_scene", "set_prop", "action"):
            self.assertNotIn(forbidden, route_text)

    def test_camera_stream_requires_saved_alias_and_current_did(self):
        api, plugin = self.build_api({"device_map": {"摄像头": "device-a"}})
        plugin.client.set_camera_hls_stream = AsyncMock()
        handler = self.web._safe_handler(api.set_camera_stream)

        for payload, status in (
            ({"alias": "未保存", "did": "device-a", "start": True}, 404),
            ({"alias": "摄像头", "did": "device-b", "start": True}, 409),
            ({"alias": "摄像头", "did": "device-a", "start": "true"}, 400),
        ):
            with self.subTest(payload=payload):
                self.set_request_payload(payload)
                self.assertEqual(asyncio.run(handler())["status_code"], status)
        plugin.client.set_camera_hls_stream.assert_not_awaited()

    def test_status_refuses_a_rebound_alias_before_reading_device(self):
        api, plugin = self.build_api({"device_map": {"客厅灯": "device-b"}})
        plugin._render_readonly_status_by_alias = AsyncMock(return_value="正常")
        handler = self.web._safe_handler(api.get_readonly_device_status)

        with patch.object(self.web.request, "query", {"alias": "客厅灯", "did": "device-a"}):
            rejected = asyncio.run(handler())
        self.assertEqual(rejected["status_code"], 409)
        plugin._render_readonly_status_by_alias.assert_not_awaited()

        with patch.object(self.web.request, "query", {"alias": "客厅灯", "did": "device-b"}):
            accepted = asyncio.run(handler())
        self.assertTrue(accepted["payload"]["ok"])
        plugin._render_readonly_status_by_alias.assert_awaited_once_with("客厅灯", for_webui=True)

    def test_spec_and_snapshot_require_current_saved_alias(self):
        api, plugin = self.build_api({"device_map": {"灯": "device-a"}})
        plugin.client.get_device_capabilities = AsyncMock(return_value={"metadata": {"properties": []}})
        plugin.client.get_status_snapshot = AsyncMock(return_value={
            "is_snapshot": True, "captured_at": "2026-01-01T10:00:00+00:00", "states": {"on": "True"},
        })
        with patch.object(self.web.request, "query", {"alias": "灯", "did": "wrong"}):
            denied = asyncio.run(self.web._safe_handler(api.get_device_spec)())
        self.assertEqual(denied["status_code"], 409)
        plugin.client.get_device_capabilities.assert_not_awaited()
        with patch.object(self.web.request, "query", {"alias": "灯", "did": "device-a"}):
            result = asyncio.run(api.get_device_spec())
            snapshot = asyncio.run(api.get_device_snapshot())
        self.assertTrue(result["payload"]["ok"])
        self.assertTrue(snapshot["payload"]["is_snapshot"])
        plugin.client.get_device_capabilities.assert_awaited_once_with(
            "device-a", include_metadata=True, refresh=False,
        )

    def test_speaker_requires_independent_opt_in_and_bound_did(self):
        api, plugin = self.build_api(
            {"device_map": {"音箱": "speaker-a"}},
            {"did_to_model": {"speaker-a": "xiaomi.wifispeaker.oh2p"}},
        )
        plugin.client.broadcast_text = AsyncMock(return_value=True)
        self.set_request_payload({"alias": "音箱", "did": "speaker-a", "text": "测试",
                                  "confirm": True, "revision": api._speaker_revision()})
        denied = asyncio.run(self.web._safe_handler(api.broadcast_speaker)())
        self.assertEqual(denied["status_code"], 403)
        plugin.client.broadcast_text.assert_not_awaited()
        self.set_request_payload({
            "alias": "音箱", "did": "speaker-a", "authorized": True,
            "confirm": True, "revision": api._speaker_revision(),
        })
        previous_mapping_revision = self.mapping_revision(api)
        result = asyncio.run(api.save_speaker_settings())
        self.assertTrue(result["payload"]["authorized"])
        self.assertEqual(result["payload"]["previous_mapping_revision"], previous_mapping_revision)
        self.assertEqual(result["payload"]["mapping_revision"], self.mapping_revision(api))
        self.assertNotEqual(result["payload"]["mapping_revision"], previous_mapping_revision)
        self.set_request_payload({"alias": "音箱", "did": "speaker-a", "text": "测试",
                                  "confirm": True, "revision": api._speaker_revision()})
        result = asyncio.run(api.broadcast_speaker())
        self.assertTrue(result["payload"]["confirmed"])
        plugin.client.broadcast_text.assert_awaited_once()
        self.assertEqual(plugin.client.broadcast_text.await_args.args, ("speaker-a", "测试", "音箱"))
        self.assertTrue(plugin.client.broadcast_text.await_args.kwargs["authorization_guard"]())
        plugin.config["device_map"] = {"音箱": "speaker-b"}
        self.set_request_payload({"alias": "音箱", "did": "speaker-b", "text": "测试",
                                  "confirm": True, "revision": api._speaker_revision()})
        denied = asyncio.run(self.web._safe_handler(api.broadcast_speaker)())
        self.assertEqual(denied["status_code"], 403)

    def test_speaker_errors_distinguish_rejection_and_uncertainty(self):
        api, plugin = self.build_api(
            {"device_map": {"音箱": "speaker-a"}, "speaker_tool": {
                "enable": True, "allowed_devices": ["speaker-a"], "account": "a" * 64,
            }},
            {"did_to_model": {"speaker-a": "xiaomi.wifispeaker.oh2p"}},
        )
        self.set_request_payload({"alias": "音箱", "did": "speaker-a", "text": "测试",
                                  "confirm": True, "revision": api._speaker_revision()})
        for reason, status, message in (
            ("device_not_found", 404, "未下发"),
            ("control_permission_changed", 409, "未下发"),
            ("cloud_rejected:-1", 502, "拒绝"),
            ("operation_outcome_unknown", 502, "结果未知"),
        ):
            with self.subTest(reason=reason):
                plugin.client.broadcast_text = AsyncMock(side_effect=self.web.MiHomeControlError(reason))
                response = asyncio.run(self.web._safe_handler(api.broadcast_speaker)())
                self.assertEqual(response["status_code"], status)
                self.assertIn(message, response["payload"]["error"])

    def test_speaker_confirmation_does_not_carry_over_to_a_different_account(self):
        api, plugin = self.build_api(
            {"device_map": {"音箱": "speaker-a"}, "speaker_tool": {
                "enable": True, "allowed_devices": ["speaker-a"], "account": "a" * 64,
            }},
            {"did_to_model": {"speaker-a": "xiaomi.wifispeaker.oh2p"}},
        )
        plugin.client.broadcast_text = AsyncMock()
        revision = api._speaker_revision()
        target = {"alias": "音箱", "did": "speaker-a", "text": "测试", "revision": revision}
        self.set_request_payload(target)
        handler = self.web._safe_handler(api.broadcast_speaker)
        self.assertEqual(asyncio.run(handler())["status_code"], 400)
        plugin.client.account = "b" * 64
        self.set_request_payload({**target, "confirm": True})
        self.assertEqual(asyncio.run(handler())["status_code"], 409)
        self.set_request_payload({**target, "confirm": True, "revision": api._speaker_revision()})
        self.assertEqual(asyncio.run(handler())["status_code"], 403)
        plugin.client.broadcast_text.assert_not_awaited()

    def test_statistics_range_and_target_validation(self):
        api, plugin = self.build_api({"device_map": {"灯": "device-a"}})
        plugin.client.get_observed_history = AsyncMock(return_value={"points": []})
        handler = self.web._safe_handler(api.get_device_statistics)
        with patch.object(self.web.request, "query", {
            "alias": "灯", "did": "device-a", "source": "observed", "days": "999",
        }):
            self.assertEqual(asyncio.run(handler())["status_code"], 400)
        with patch.object(self.web.request, "query", {
            "alias": "灯", "did": "wrong", "source": "observed", "days": "1",
        }):
            self.assertEqual(asyncio.run(handler())["status_code"], 409)
        plugin.client.get_observed_history.assert_not_awaited()
        with patch.object(self.web.request, "query", {
            "alias": "灯", "did": "device-a", "source": "observed", "days": "1",
        }):
            self.assertTrue(asyncio.run(handler())["payload"]["ok"])
        plugin.client.get_observed_history.assert_awaited_once_with("device-a", 1)

    def test_diagnostics_can_exclude_cached_errors(self):
        api, plugin = self.build_api()
        original = asyncio.run(api.get_diagnostics())
        self.assertEqual(plugin.data_manager.load_count, 1)
        self.assertIn("recent_errors", {check["code"] for check in original["payload"]["checks"]})
        self.set_request_payload({"include_cached_errors": False})
        response = asyncio.run(api.run_diagnostics())
        self.assertEqual(plugin.data_manager.load_count, 2)
        codes = {check["code"] for check in response["payload"]["checks"]}
        self.assertNotIn("recent_errors", codes)

    def test_handler_returns_distinct_authorization_errors(self):
        for error, expected in (
            ("session_changed", "会话已变更"),
            ("login_required", "请先扫码登录"),
            ("login_expired", "登录已失效"),
        ):
            with self.subTest(error=error):
                handler = self.web._safe_handler(AsyncMock(side_effect=self.web.MiHomeAuthError(error)))
                response = asyncio.run(handler())
                self.assertEqual(response["status_code"], 401)
                self.assertIn(expected, response["payload"]["error"])

    def test_camera_stream_returns_a_non_cacheable_address(self):
        api, plugin = self.build_api({"device_map": {"摄像头": "device-a"}})
        url = "https://cn01.livestreaming.io.mi.com/test.m3u8"
        plugin.client.set_camera_hls_stream = AsyncMock(return_value=url)
        self.set_request_payload({"alias": "摄像头", "did": "device-a", "start": True})

        def respond(payload, **_):
            return types.SimpleNamespace(payload=payload, headers={})

        with patch.object(self.web, "json_response", side_effect=respond):
            response = asyncio.run(api.set_camera_stream())
        self.assertEqual(response.payload, {"ok": True, "url": url})
        self.assertIn("no-store", response.headers["Cache-Control"])
        plugin.client.set_camera_hls_stream.assert_awaited_once_with("device-a", True, "摄像头")

    def test_camera_stream_distinguishes_cloud_and_schema_failures(self):
        api, plugin = self.build_api({"device_map": {"摄像头": "device-a"}})
        handler = self.web._safe_handler(api.set_camera_stream)
        self.set_request_payload({"alias": "摄像头", "did": "device-a", "start": True})

        for error, status, message in (
            ("camera_stream_schema_mismatch", 422, "未下发指令"),
            ("camera_stream_invalid_url", 502, "请尝试停止取流"),
            ("camera_stream_unconfirmed", 502, "云端未确认"),
        ):
            with self.subTest(error=error):
                plugin.client.set_camera_hls_stream = AsyncMock(
                    side_effect=self.web.MiHomeControlError(error),
                )
                response = asyncio.run(handler())
                self.assertEqual(response["status_code"], status)
                self.assertIn(message, response["payload"]["error"])

    def test_mapping_validation_accepts_multiple_aliases_for_one_did(self):
        api, _plugin = self.build_api()
        device_map, category_map = api._parse_mapping_rows(
            {
                "mappings": [
                    {"alias": "客厅灯", "did": "123", "category": "开关类别"},
                    {"alias": "阅读灯", "did": "123", "category": "开关类别"},
                ]
            }
        )
        self.assertEqual(
            device_map,
            {"客厅灯": "123", "阅读灯": "123"},
        )
        self.assertEqual(category_map["客厅灯"], "开关类别")

    def test_category_only_save_updates_the_original_json_and_preserves_control(self):
        mapping = {"客厅空调": "123", "客厅冷气": "123"}
        categories = {"客厅空调": "开关类别", "客厅冷气": "无类别"}
        control = {"enable": True, "admin_only": True, "allowed_devices": list(mapping)}
        api, plugin = self.build_api({
            "device_map": json.dumps(mapping), "device_category_map": json.dumps(categories),
            "control_tool": control,
        })
        submission = {
            "mappings": [
                {"alias": alias, "did": did, "category": "空调类别"}
                for alias, did in mapping.items()
            ],
            "revision": self.mapping_revision(api),
        }
        self.set_request_payload(submission)
        preview = asyncio.run(api.save_device_mappings())["payload"]
        self.assertEqual(json.loads(plugin.config["device_category_map"]), categories)
        self.assertEqual(plugin.config.save_count, 0)
        self.assertEqual(len(preview["changes"]["changed"]), 2)
        self.assertEqual(preview["changes"]["control_allowlist_removed"], [])
        self.set_request_payload({**submission, "revision": preview["revision"], "confirm": True})
        self.assertTrue(asyncio.run(api.save_device_mappings())["payload"]["saved"])
        self.assertEqual(json.loads(plugin.config["device_category_map"]), dict.fromkeys(mapping, "空调类别"))
        self.assertEqual(json.loads(plugin.config["device_map"]), mapping)
        self.assertEqual(plugin.config["control_tool"], control)
        self.assertEqual(plugin.config.save_count, 1)

    def test_plug_category_roundtrips_and_matches_reported_model(self):
        api, _plugin = self.build_api(state={"did_to_model": {"123": "cuco.plug.v3"}})
        _devices, categories = api._parse_mapping_rows({"mappings": [
            {"alias": "插座", "did": "123", "category": "插座类别"},
        ]})
        self.assertEqual(categories["插座"], "插座类别")
        rows = asyncio.run(api.get_devices())["payload"]["devices"]
        self.assertTrue(rows[0]["profile_matched"])
        self.assertIn("插座类别", self.web.CATEGORY_OPTIONS)
        script = (PAGE_DIR / "app.js").read_text(encoding="utf-8")
        category_source = re.search(r"const DEVICE_CATEGORIES = Object.freeze\((\[.*?\])\);", script, re.DOTALL)
        self.assertEqual(json.loads(category_source.group(1).replace(",\n]", "\n]")), list(self.web.CATEGORY_OPTIONS))

    def test_mapping_save_is_confirmed_once_and_preserves_orphan_category(self):
        api, plugin = self.build_api(
            {
                "device_map": '{"旧别名": "123"}',
                "device_category_map": (
                    '{"旧别名": "开关类别", "待绑定设备": "空调类别"}'
                ),
            }
        )
        payload = {
            "mappings": [
                {
                    "alias": "客厅灯",
                    "did": "123",
                    "category": "开关类别",
                }
            ],
            "confirm": True,
            "revision": self.mapping_revision(api),
        }
        self.set_request_payload(payload)
        response = asyncio.run(api.save_device_mappings())

        self.assertTrue(response["payload"]["saved"])
        self.assertEqual(plugin.config.save_count, 1)
        self.assertIn("客厅灯", plugin.config["device_map"])
        self.assertNotIn("\\u5ba2", plugin.config["device_map"])
        saved_categories = json.loads(plugin.config["device_category_map"])
        self.assertEqual(saved_categories["待绑定设备"], "空调类别")

    def test_invalid_mapping_does_not_modify_config(self):
        original = {
            "device_map": '{"客厅灯": "123"}',
            "device_category_map": '{"客厅灯": "开关类别"}',
        }
        api, plugin = self.build_api(original)
        self.set_request_payload(
            {
                "mappings": [
                    {
                        "alias": " 客厅灯",
                        "did": "123",
                        "category": "开关类别",
                    }
                ],
                "confirm": True,
                "revision": self.mapping_revision(api),
            }
        )
        with self.assertRaises(self.web.WebAPIError):
            asyncio.run(api.save_device_mappings())
        self.assertEqual(dict(plugin.config), original)
        self.assertEqual(plugin.config.save_count, 0)

    def test_mapping_rebind_fails_closed_for_control_allowlist(self):
        api, plugin = self.build_api(
            {
                "device_map": '{"客厅灯": "old-did"}',
                "device_category_map": '{"客厅灯": "开关类别"}',
                "control_tool": {
                    "enable": True,
                    "admin_only": True,
                    "allowed_devices": ["客厅灯"],
                },
            }
        )
        self.set_request_payload(
            {
                "mappings": [
                    {
                        "alias": "客厅灯",
                        "did": "new-did",
                        "category": "开关类别",
                    }
                ],
                "confirm": True,
                "revision": self.mapping_revision(api),
            }
        )

        response = asyncio.run(api.save_device_mappings())

        self.assertTrue(response["payload"]["saved"])
        self.assertEqual(
            response["payload"]["changes"]["control_allowlist_removed"],
            ["客厅灯"],
        )
        self.assertEqual(
            plugin.config["control_tool"]["allowed_devices"],
            [],
        )
        self.assertEqual(
            response["payload"]["tool_revision"],
            self.tool_revision(api),
        )

    def test_mapping_preview_rejects_stale_native_config_revision(self):
        api, plugin = self.build_api(
            {
                "device_map": '{"客厅灯": "old-did"}',
                "device_category_map": '{"客厅灯": "开关类别"}',
            }
        )
        stale_revision = self.mapping_revision(api)
        plugin.config["device_map"] = '{"卧室灯": "new-did"}'
        self.set_request_payload(
            {
                "mappings": [
                    {
                        "alias": "客厅灯",
                        "did": "old-did",
                        "category": "开关类别",
                    }
                ],
                "revision": stale_revision,
            }
        )

        with self.assertRaises(self.web.WebAPIError) as raised:
            asyncio.run(api.save_device_mappings())

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("插件设置", raised.exception.message)
        self.assertEqual(plugin.config.save_count, 0)

    def test_sensitive_login_values_are_redacted(self):
        redacted = self.web._redact_text(
            "https://account.xiaomi.com/a?ticket=abc "
            "serviceToken=secret-value psecurity=p-secret "
            "nonce=nonce-secret pass_o=pass-secret"
        )
        self.assertNotIn("abc", redacted)
        self.assertNotIn("secret-value", redacted)
        self.assertNotIn("p-secret", redacted)
        self.assertNotIn("nonce-secret", redacted)
        self.assertNotIn("pass-secret", redacted)
        self.assertIn("已隐藏", redacted)

    def test_spec_type_suggestions_do_not_change_configured_mapping(self):
        urn = "urn:miot-spec-v2:device:outlet:0000A002:example-plug:1"
        api, plugin = self.build_api(state={
            "did_to_name": {"did-1": "插座"},
            "did_to_model": {"did-1": "unknown.plug"},
            "did_to_spec_type": {"did-1": urn},
        })
        row = api._cached_device_rows()[0]
        self.assertEqual(row["suggested_category"], "插座类别")
        self.assertFalse(row["configured"])
        self.assertEqual(row["mappings"], [])
        self.assertFalse(row["profile_matched"])

    def test_cached_device_rows_reuses_one_state_snapshot(self):
        api, plugin = self.build_api(
            state={
                "did_to_name": {"did-1": "客厅灯"},
                "did_to_model": {"did-1": "example.light.v1"},
            }
        )

        rows = api._cached_device_rows()

        self.assertEqual(plugin.data_manager.load_count, 1)
        self.assertEqual(rows[0]["did"], "did-1")
        self.assertEqual(rows[0]["name"], "客厅灯")

    def test_device_rows_keep_cached_shared_devices_after_partial_sync(self):
        api, _plugin = self.build_api(
            config={"device_map": {"共享灯": "shared-a", "空别名": "", "无设备": None}},
            state={"did_to_name": {"own-a": "新名称", "shared-a": "共享灯"}},
        )
        api._device_snapshot = api._compact_device_snapshot([
            {"did": "own-a", "name": "旧名称", "isOnline": True},
            {"did": "old-a", "name": "已移除"},
        ])

        rows = {row["did"]: row for row in api._cached_device_rows()}

        self.assertEqual(set(rows), {"own-a", "shared-a"})
        self.assertEqual(rows["own-a"]["name"], "新名称")
        self.assertTrue(rows["own-a"]["online"])
        self.assertIsNone(rows["shared-a"]["online"])
        self.assertFalse(rows["shared-a"].get("missing_from_cloud", False))

    def test_status_counts_cached_and_configured_devices_without_building_rows(self):
        api, plugin = self.build_api(
            config={"device_map": {"客厅灯": "did-1", "备用灯": "did-1", "旧设备": "gone"}},
            state={
                "did_to_name": {"did-1": "客厅灯", "did-2": "插座"},
                "did_to_model": {"did-1": "example.light.v1"},
                "scenes": [],
            }
        )

        with patch.object(api, "_cached_device_rows", side_effect=AssertionError("detail rows")):
            response = asyncio.run(api.get_status())

        self.assertTrue(response["payload"]["ok"])
        self.assertEqual(response["payload"]["summary"]["cloud_device_count"], 2)
        self.assertEqual(response["payload"]["summary"]["configured_alias_count"], 3)
        self.assertEqual(response["payload"]["summary"]["unmapped_device_count"], 1)
        self.assertEqual(plugin.data_manager.load_count, 1)

    def test_status_keeps_cloud_failure_out_of_authorization_state(self):
        api, _plugin = self.build_api(
            state={
                "auth_exists": True,
                "last_login_error": "拉取云端设备列表超时",
            }
        )

        auth = asyncio.run(api.get_status())["payload"]["auth"]

        self.assertEqual(auth["last_error_scope"], "cloud_connection")
        self.assertEqual(auth["credential_state"], "present")
        self.assertFalse(auth["authorization_problem"])

    def test_status_marks_explicit_auth_failure_as_invalid(self):
        api, _plugin = self.build_api(
            state={
                "auth_exists": True,
                "last_login_error": "鉴权失效",
            }
        )

        auth = asyncio.run(api.get_status())["payload"]["auth"]

        self.assertEqual(auth["last_error_scope"], "authorization")
        self.assertEqual(auth["credential_state"], "invalid")
        self.assertTrue(auth["authorization_problem"])

    def test_unreadable_credentials_keep_account_snapshot_after_failed_logout(self):
        api, plugin = self.build_api()
        message = "登录凭证路径无法访问，请检查插件数据目录权限"
        plugin.client.get_login_status = AsyncMock(return_value={
            "auth_exists": None, "credential_storage_error": message,
        })
        plugin.client.logout = AsyncMock(side_effect=self.web.MiHomeCredentialStorageError(message))
        api._device_snapshot = {"123": (True, False)}
        response = asyncio.run(api.get_status())
        auth = response["payload"]["auth"]
        self.assertEqual(auth["credential_state"], "attention")
        self.assertIn("权限", auth["last_login_error"])
        self.set_request_payload({"confirm": "退出登录"})
        response = asyncio.run(self.web._safe_handler(api.logout)())
        self.assertEqual(response["status_code"], 503)
        self.assertEqual(response["payload"]["error"], message)
        self.assertEqual(api._device_snapshot, {"123": (True, False)})

    def test_auth_poll_prefers_current_terminal_login_detail(self):
        api, plugin = self.build_api()

        async def get_login_status(_state=None):
            return {
                "auth_exists": True,
                "last_login_error": "鉴权失效",
                "credential_storage_error": (
                    "登录凭证已保存，但插件状态记录保存失败，"
                    "请检查数据目录权限"
                ),
            }

        plugin.client = types.SimpleNamespace(
            get_login_status=get_login_status,
        )
        api._login_result = {
            "status": "error",
            "message": "登录失败，请查看诊断信息或 AstrBot 日志。",
            "detail": (
                "登录凭证已保存，但插件状态记录保存失败，"
                "请检查数据目录权限"
            ),
        }

        auth = asyncio.run(api.get_auth_status())["payload"]

        self.assertEqual(auth["last_error_scope"], "credential_storage")
        self.assertEqual(auth["credential_state"], "attention")
        self.assertFalse(auth["authorization_problem"])
        self.assertIn("插件状态记录保存失败", auth["last_login_error"])
        overview_auth = asyncio.run(api.get_status())["payload"]["auth"]
        self.assertEqual(
            overview_auth["last_error_scope"],
            "credential_storage",
        )
        self.assertEqual(
            overview_auth["last_login_error"],
            auth["last_login_error"],
        )

    def test_auth_poll_converts_recovered_state_write_to_success(self):
        api, plugin = self.build_api()

        async def get_login_status(_state=None):
            return {
                "auth_exists": True,
                "last_login_at": "2026-07-24 12:00:00",
                "last_login_error": "",
                "credential_storage_error": "",
                "login_state_recovered": True,
            }

        plugin.client = types.SimpleNamespace(
            get_login_status=get_login_status,
        )
        api._login_result = {
            "status": "error",
            "message": "登录失败，请查看诊断信息或 AstrBot 日志。",
            "detail": (
                "登录凭证已保存，但插件状态记录保存失败，"
                "请检查数据目录权限"
            ),
        }

        auth = asyncio.run(api.get_auth_status())["payload"]

        self.assertEqual(auth["status"], "success")
        self.assertEqual(auth["detail"], "")
        self.assertEqual(auth["last_login_error"], "")

    def test_status_distinguishes_failed_login_flow_without_credentials(self):
        api, _plugin = self.build_api(
            state={
                "auth_exists": False,
                "last_login_error": "授权确认已超时 (120秒)",
            }
        )

        auth = asyncio.run(api.get_status())["payload"]["auth"]

        self.assertEqual(auth["last_error_scope"], "login_flow")
        self.assertEqual(auth["credential_state"], "missing")
        self.assertFalse(auth["authorization_problem"])

    def test_diagnostics_separates_saved_credentials_and_cloud_failure(self):
        api, _plugin = self.build_api()

        checks = api._diagnostic_checks(
            {
                "auth_exists": True,
                "last_login_error": "网络异常: ConnectionError",
            }
        )
        by_code = {item["code"]: item for item in checks}

        self.assertEqual(by_code["auth"]["level"], "success")
        self.assertEqual(by_code["cloud_connection"]["level"], "warning")
        self.assertIn("网络异常", by_code["cloud_connection"]["message"])

    def test_device_snapshot_discards_unused_upstream_fields(self):
        snapshot = self.web.MiHomeWebAPI._compact_device_snapshot(
            [
                {
                    "did": "did-1",
                    "name": "客厅灯",
                    "model": "example.light.v1",
                    "isOnline": True,
                    "is_shared": True,
                    "token": "must-not-be-kept",
                    "large_payload": "x" * 1000,
                }
            ]
        )

        self.assertEqual(snapshot, {"did-1": (True, True)})

    def test_login_payload_hides_raw_url_and_blocks_parallel_operations(self):
        api, _plugin = self.build_api()

        async def scenario():
            task = asyncio.create_task(asyncio.sleep(60))
            api._login_task = task
            api._login_qr_url = (
                "https://ak.account.xiaomi.com/longPolling/login?"
                "opaque=secret"
            )
            api._login_qr_image = "data:image/svg+xml;base64,PHN2Zy8+"
            api._login_qr_created_at = self.web.time.monotonic()
            api._login_qr_revision = "7"
            try:
                payload = api._login_status_payload()
                self.assertNotIn("qr_url", payload)
                self.assertEqual(
                    payload["qr_image"],
                    "data:image/svg+xml;base64,PHN2Zy8+",
                )
                self.assertTrue(payload["qr_available"])
                self.assertEqual(payload["qr_revision"], "7")
                cached_payload = api._login_status_payload("7")
                self.assertEqual(cached_payload["qr_image"], "")
                self.assertTrue(cached_payload["qr_available"])
                self.assertEqual(cached_payload["qr_revision"], "7")
                with self.assertRaises(self.web.WebAPIError) as raised:
                    api._ensure_operation_available()
                self.assertEqual(raised.exception.status_code, 409)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(scenario())

    def test_sensitive_responses_disable_browser_caching(self):
        original = self.web.json_response

        class Response:
            def __init__(self):
                self.headers = {}

        self.web.json_response = lambda *_args, **_kwargs: Response()
        try:
            response = self.web._sensitive_json_response({"ok": True})
        finally:
            self.web.json_response = original

        self.assertEqual(
            response.headers["Cache-Control"],
            "no-store, max-age=0",
        )
        self.assertEqual(response.headers["Pragma"], "no-cache")

    def test_login_url_can_be_extracted_from_split_worker_output(self):
        client = object.__new__(self.client_module.MiHomeClient)
        login_url = (
            "https://ak.account.xiaomi.com/longPolling/login?"
            "opaque=secret-ticket"
        )
        encoded = base64.urlsafe_b64encode(login_url.encode()).decode()
        split_at = len(encoded) // 2
        extracted = client._extract_qr_url_from_buffer(
            "开始登录\n"
            f"{self.client_module.WORKER_QR_PAYLOAD_START}"
            f"{encoded[:split_at]}\n{encoded[split_at:]}"
            f"{self.client_module.WORKER_QR_PAYLOAD_END}\n"
            "DEBUG: worker stopped"
        )
        self.assertEqual(extracted, login_url)

    def test_worker_passes_direct_login_url_and_reuses_login_data(self):
        worker = load_login_worker_module()
        client = object.__new__(self.client_module.MiHomeClient)
        login_data = {
            "loginUrl": (
                "https://ak.account.xiaomi.com/longPolling/login?"
                "opaque=direct-login"
            ),
            "qr": (
                "https://account.xiaomi.com/pass/qr/login?"
                "opaque=image-resource"
            ),
            "lp": "https://account.xiaomi.com/longPolling/login?opaque=wait",
        }

        class FakeAPI:
            auth_data = {}

            def __init__(self):
                self.completed_with = None

            def _get_qr_login_data(self):
                return login_data

            def _complete_qr_login(self, value):
                self.completed_with = value
                return {"status": "ok"}

        api = FakeAPI()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = worker._login_with_direct_qr(api)

        worker_output = output.getvalue()
        self.assertEqual(result, {"status": "ok"})
        self.assertIs(api.completed_with, login_data)
        self.assertNotIn(login_data["loginUrl"], worker_output)
        self.assertNotIn(login_data["qr"], worker_output)
        self.assertNotIn(login_data["lp"], worker_output)
        self.assertEqual(
            client._extract_qr_url_from_buffer(worker_output),
            login_data["loginUrl"],
        )

    def test_worker_refresh_path_does_not_emit_qr(self):
        worker = load_login_worker_module()

        class FakeAPI:
            auth_data = {"refreshed": True}

            @staticmethod
            def _get_qr_login_data():
                return {"refreshed": True}

            @staticmethod
            def _complete_qr_login(_value):
                raise AssertionError("刷新成功后不应进入扫码长轮询")

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = worker._login_with_direct_qr(FakeAPI())

        self.assertEqual(result, {"refreshed": True})
        self.assertNotIn(worker.WORKER_QR_PAYLOAD_START, output.getvalue())

    def test_qr_image_url_without_worker_marker_is_ignored(self):
        client = object.__new__(self.client_module.MiHomeClient)
        image_url = (
            "https://account.xiaomi.com/pass/qr/login?"
            "opaque=image-resource"
        )
        self.assertEqual(
            client._extract_qr_url_from_buffer(
                f"也可以访问链接查看二维码图片: {image_url}"
            ),
            "",
        )
        encoded = base64.urlsafe_b64encode(image_url.encode()).decode()
        marked_payload = (
            f"{self.client_module.WORKER_QR_PAYLOAD_START}{encoded}"
            f"{self.client_module.WORKER_QR_PAYLOAD_END}"
        )
        self.assertEqual(
            client._extract_qr_url_from_buffer(marked_payload),
            "",
        )

    def test_login_payload_rejects_lookalike_domain(self):
        client = object.__new__(self.client_module.MiHomeClient)
        malicious = (
            "https://account.xiaomi.com.example.test/longPolling/login?"
            "opaque=malicious"
        )
        encoded = base64.urlsafe_b64encode(malicious.encode()).decode()
        payload = (
            f"{self.client_module.WORKER_QR_PAYLOAD_START}{encoded}"
            f"{self.client_module.WORKER_QR_PAYLOAD_END}"
        )
        self.assertEqual(client._extract_qr_url_from_buffer(payload), "")

    def test_logout_clears_account_snapshot_and_preserves_mappings(self):
        api, plugin = self.build_api(
            {
                "device_map": '{"旧账号设备": "123"}',
                "device_category_map": '{"旧账号设备": "开关类别"}',
            }
        )

        class LogoutClient:
            async def logout(self):
                return True

            async def get_login_status(self):
                return {"auth_exists": False}

        plugin.client = LogoutClient()
        api._device_snapshot = {"123": (False, True)}
        api._device_snapshot_at = "2026-07-24 12:00:00"
        self.set_request_payload({"confirm": "退出登录"})

        response = asyncio.run(api.logout())

        self.assertTrue(response["payload"]["credential_removed"])
        self.assertEqual(api._device_snapshot, {})
        self.assertEqual(api._device_snapshot_at, "")
        self.assertIn("旧账号设备", plugin.config["device_map"])
        self.assertIn("旧账号设备", plugin.config["device_category_map"])

    def test_control_tool_requires_confirmation_and_valid_allowlist(self):
        api, plugin = self.build_api(
            {
                "device_map": '{"客厅灯": "123"}',
                "device_category_map": '{"客厅灯": "开关类别"}',
            }
        )
        payload = {
            "enable_readonly_tool": False,
            "scene_tool": {"enable": False, "admin_only": True},
            "control_tool": {
                "enable": True,
                "admin_only": True,
                "allowed_devices": ["客厅灯"],
            },
            "revision": self.tool_revision(api),
        }
        self.set_request_payload(payload)
        with self.assertRaises(self.web.WebAPIError) as raised:
            asyncio.run(api.save_tool_settings())
        self.assertIn("confirm_control_tool", raised.exception.message)
        self.assertNotIn("control_tool", plugin.config)

        payload["confirm_control_tool"] = True
        self.set_request_payload(payload)
        response = asyncio.run(api.save_tool_settings())
        self.assertTrue(response["payload"]["saved"])
        self.assertEqual(
            plugin.config["control_tool"]["allowed_devices"],
            ["客厅灯"],
        )

    def test_control_tool_rejects_unmapped_alias(self):
        api, plugin = self.build_api(
            {
                "device_map": '{"客厅灯": "123"}',
                "device_category_map": '{"客厅灯": "开关类别"}',
            }
        )
        self.set_request_payload(
            {
                "enable_readonly_tool": False,
                "scene_tool": {"enable": False, "admin_only": True},
                "control_tool": {
                    "enable": True,
                    "admin_only": True,
                    "allowed_devices": ["不存在的别名"],
                },
                "confirm_control_tool": True,
                "revision": self.tool_revision(api),
            }
        )
        with self.assertRaises(self.web.WebAPIError):
            asyncio.run(api.save_tool_settings())
        self.assertNotIn("control_tool", plugin.config)

    def test_disabled_control_tool_drops_stale_allowlist_alias(self):
        api, plugin = self.build_api(
            {
                "device_map": '{"客厅灯": "123"}',
                "device_category_map": '{"客厅灯": "开关类别"}',
            }
        )
        self.set_request_payload(
            {
                "enable_readonly_tool": False,
                "scene_tool": {"enable": False, "admin_only": True},
                "control_tool": {
                    "enable": False,
                    "admin_only": True,
                    "allowed_devices": ["旧设备"],
                },
                "revision": self.tool_revision(api),
            }
        )

        response = asyncio.run(api.save_tool_settings())

        self.assertTrue(response["payload"]["saved"])
        self.assertEqual(
            plugin.config["control_tool"]["allowed_devices"],
            [],
        )

    def test_scene_tool_settings_share_native_plugin_config(self):
        api, plugin = self.build_api(
            {
                "scene_tool": {"enable": False, "admin_only": True},
                "enable_scene_tool": False,
                "scene_tool_admin_only": True,
                "enable_readonly_tool": False,
            }
        )
        self.set_request_payload(
            {
                "enable_readonly_tool": True,
                "scene_tool": {"enable": True, "admin_only": False},
                "control_tool": {
                    "enable": False,
                    "admin_only": True,
                    "allowed_devices": [],
                },
                "confirm_public_scene_tool": True,
                "revision": self.tool_revision(api),
            }
        )

        response = asyncio.run(api.save_tool_settings())

        self.assertTrue(response["payload"]["saved"])
        self.assertEqual(
            plugin.config["scene_tool"],
            {"enable": True, "admin_only": False},
        )
        self.assertTrue(plugin.config["enable_scene_tool"])
        self.assertFalse(plugin.config["scene_tool_admin_only"])
        self.assertEqual(plugin.config.save_count, 1)
        self.assertEqual(
            response["payload"]["mapping_revision"],
            self.mapping_revision(api),
        )

        # 模拟原生“插件设置”写入当前 AstrBotConfig。
        plugin.config["scene_tool"] = {"enable": False, "admin_only": True}
        self.assertEqual(
            api._tool_settings()["scene_tool"],
            {"enable": False, "admin_only": True},
        )

        # 原生设置保存会热重载插件；新实例应从同一份持久化配置回读。
        reloaded_api, _reloaded_plugin = self.build_api(dict(plugin.config))
        self.assertEqual(
            reloaded_api._tool_settings()["scene_tool"],
            {"enable": False, "admin_only": True},
        )

    def test_tool_save_rejects_stale_native_config_revision(self):
        api, plugin = self.build_api(
            {
                "scene_tool": {"enable": False, "admin_only": True},
                "enable_readonly_tool": False,
            }
        )
        response = asyncio.run(api.get_tool_settings())
        stale_revision = response["payload"]["revision"]
        plugin.config["scene_tool"] = {"enable": True, "admin_only": True}
        self.set_request_payload(
            {
                "enable_readonly_tool": True,
                "scene_tool": {"enable": False, "admin_only": True},
                "control_tool": {
                    "enable": False,
                    "admin_only": True,
                    "allowed_devices": [],
                },
                "revision": stale_revision,
            }
        )

        with self.assertRaises(self.web.WebAPIError) as raised:
            asyncio.run(api.save_tool_settings())

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("插件设置", raised.exception.message)
        self.assertEqual(plugin.config.save_count, 0)

    def test_tool_settings_roll_back_exactly_when_persistence_fails(self):
        original = {
            "device_map": '{"客厅灯": "123"}',
            "device_category_map": '{"客厅灯": "开关类别"}',
        }
        api, plugin = self.build_api()
        plugin.config = _FailingConfig(original)
        self.set_request_payload(
            {
                "enable_readonly_tool": True,
                "scene_tool": {"enable": False, "admin_only": True},
                "control_tool": {
                    "enable": True,
                    "admin_only": True,
                    "allowed_devices": ["客厅灯"],
                },
                "confirm_control_tool": True,
                "revision": self.tool_revision(api),
            }
        )
        with self.assertRaises(RuntimeError):
            asyncio.run(api.save_tool_settings())
        self.assertEqual(dict(plugin.config), original)

    def test_cancelled_mapping_and_tool_saves_restore_values_and_absent_keys(self):
        original = {
            "device_map": '{"音箱": "123"}',
            "control_tool": {"enable": True, "admin_only": True, "allowed_devices": ["音箱"]},
            "speaker_tool": {"enable": True, "allowed_devices": ["123"], "account": "a" * 64},
        }
        for kind in ("mapping", "tool"):
            with self.subTest(kind=kind):
                api, plugin = self.build_api(original)
                if kind == "mapping":
                    handler = api.save_device_mappings
                    self.set_request_payload({
                        "mappings": [], "confirm": True, "revision": self.mapping_revision(api),
                    })
                else:
                    handler = api.save_tool_settings
                    self.set_request_payload({
                        "enable_readonly_tool": True,
                        "scene_tool": {"enable": False, "admin_only": True},
                        "control_tool": {"enable": False, "admin_only": True, "allowed_devices": []},
                        "revision": self.tool_revision(api),
                    })

                async def cancel_during_persistence():
                    started = asyncio.Event()

                    async def save_config():
                        started.set()
                        await asyncio.Future()

                    plugin.config.save_config = save_config
                    task = asyncio.create_task(handler())
                    await asyncio.wait_for(started.wait(), timeout=2)
                    self.assertNotEqual(dict(plugin.config), original)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertFalse(api._operation_lock.locked())

                asyncio.run(cancel_during_persistence())
                self.assertEqual(dict(plugin.config), original)


class WebUIStaticContractTests(unittest.TestCase):
    def test_page_uses_bridge_without_direct_dashboard_access(self):
        html = (PAGE_DIR / "index.html").read_text(encoding="utf-8")
        script = (PAGE_DIR / "app.js").read_text(encoding="utf-8")
        style = (PAGE_DIR / "style.css").read_text(encoding="utf-8")

        self.assertIn("./style.css", html)
        self.assertIn("./app.js", html)
        self.assertIn("window.AstrBotPluginPage", script)
        self.assertRegex(script, r"\bbridge\.ready\s*\(")
        self.assertIn("bridge.apiGet", script)
        self.assertIn("bridge.apiPost", script)
        self.assertIn("context.isDark", script)
        self.assertIn("await bridge.ready()", script)
        self.assertLess(
            script.index("account.running ??"),
            script.index("account.login_in_progress ??"),
        )
        self.assertIn("#12875d", style.lower())
        self.assertNotIn("#ff6900", style.lower())
        self.assertIn('id="save-device-mappings"', html)
        self.assertRegex(
            script,
            r'\$\("#save-device-mappings"\)\.addEventListener\("click", '
            r'(?:reviewAndSaveMappings|\(\) => reviewAndSaveMappings\(\))\)',
        )
        self.assertIn(".save-dock { display: none !important; }", style)
        self.assertIn("state.tools = normalizeTools(saved)", script)
        self.assertIn('"有未保存修改"', script)
        self.assertIn('"等待读取"', script)
        self.assertIn("await awaitAll([", script)
        self.assertIn("setMappingEditingDisabled(true)", script)
        self.assertIn("setToolEditingDisabled(true)", script)
        self.assertIn("state.configGeneration += 1", script)
        self.assertIn("state.deviceLoading = true", script)
        self.assertIn("state.toolLoading = true", script)
        for forbidden in (
            "fetch(",
            "window.confirm",
            "window.prompt",
            "localStorage",
            "sessionStorage",
            "window.parent",
            "parent.document",
        ):
            self.assertNotIn(forbidden, script)

    def test_frontend_contains_server_confirmation_contracts(self):
        script = (PAGE_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn('confirm: "退出登录"', script)
        self.assertRegex(script, r"confirm\s*:\s*true")
        self.assertIn("confirm_public_scene_tool", script)
        self.assertIn("confirm_control_tool", script)
        self.assertIn("confirm_public_control_tool", script)
        self.assertIn("data-control-alias", script)
        self.assertIn("revision: baseRevision", script)
        self.assertIn("revision: previewRevision", script)
        self.assertIn("state.loaded.tools", script)
        self.assertIn("saved && saved.mapping_revision", script)
        self.assertIn("Tool 设置有未保存修改", script)
        self.assertIn("设备映射有未保存修改", script)
        self.assertIn("root.text", script)
        self.assertNotIn("蒸烤锅类别", script)

    def test_frontend_does_not_overstate_credential_validity(self):
        script = (PAGE_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("credential_present", script)
        self.assertIn("accountErrorScope", script)
        self.assertIn("authorization", script)
        self.assertIn("cloud_connection", script)
        self.assertIn("login_flow", script)
        self.assertIn("授权已失效", script)
        self.assertIn("云端连接异常", script)
        self.assertIn("登录未完成", script)
        self.assertIn(
            "if (!running && (auth.last_login_error || auth.error))",
            script,
        )
        self.assertIn("shouldContinue = running", script)
        self.assertIn("authPolling: false", script)
        self.assertIn("authPollPending: false", script)
        self.assertIn("authStarting: false", script)
        self.assertIn("authStartPending: false", script)
        self.assertIn("setLoginButtonsBusy(true)", script)
        self.assertIn("正在核对登录状态", script)
        self.assertIn("登录状态暂时无法读取", script)
        self.assertIn("将在后台自动重试", script)
        self.assertIn("scheduleAuthPoll(true)", script)
        self.assertIn("if (state.authPolling)", script)
        self.assertIn("state.authPolling = false", script)
        self.assertIn(
            "if (shouldContinue || pending) scheduleAuthPoll()",
            script,
        )
        poll_start = script.index("async function pollAuthStatus()")
        self.assertLess(
            script.index("if (terminalFailure)", poll_start),
            script.index("if (isLoggedIn(auth) && !running)", poll_start),
        )
        self.assertLess(
            script.index("? SCAN_GUIDANCE", script.index('"#account-description"')),
            script.index(": loginError ||", script.index('"#account-description"')),
        )
        self.assertNotIn("授权有效", script)
        self.assertNotIn("登录凭证当前可用", script)
        self.assertNotIn("服务正常", script)

        html = (PAGE_DIR / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("页面不含", html)

        style = (PAGE_DIR / "style.css").read_text(encoding="utf-8")
        self.assertIn("#0d7650", style.lower())

    def test_qr_is_generated_locally_and_never_sent_to_third_party(self):
        backend = WEB_API_PATH.read_text(encoding="utf-8")
        client = (ROOT / "mihome_client.py").read_text(encoding="utf-8")
        worker = (ROOT / "_login_worker.py").read_text(encoding="utf-8")
        main = MAIN_PATH.read_text(encoding="utf-8")
        requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        html = (PAGE_DIR / "index.html").read_text(encoding="utf-8")
        script = (PAGE_DIR / "app.js").read_text(encoding="utf-8")

        self.assertIn("_build_qr_data_uri", backend)
        self.assertIn("SvgPathFillImage", backend)
        self.assertIn('"qr_image": qr_image', backend)
        self.assertIn('"qr_available": qr_available', backend)
        self.assertIn("known_qr_revision != qr_revision", backend)
        self.assertNotIn('"qr_url": qr_url', backend)
        self.assertIn("self._extract_qr_url_from_buffer(full_buffer)", client)
        self.assertIn("[米家登录输出已隐藏]", client)
        self.assertIn('login_data.get("loginUrl")', worker)
        self.assertIn("complete_login(login_data)", worker)
        self.assertIn("urlsafe_b64encode", worker)
        self.assertNotIn("api.login()", worker)
        self.assertRegex(requirements, r"(?m)^qrcode==8\.2$")
        self.assertIn("svg\\+xml", script)
        self.assertIn("state.authQrRevision", script)
        self.assertIn("qr_revision: state.authQrRevision", script)
        self.assertIn("requestId !== state.authRequestId", script)
        self.assertIn("requestId !== state.drawerRequestId", script)
        self.assertNotIn("normalizeAuthUrl", script)
        self.assertNotIn("auth-link", script)
        self.assertIn("设置 → 小米账号 → 右上角“扫一扫”", html)
        self.assertIn("米家、小米商城、小爱音箱", html)
        self.assertIn("微信、微博、QQ“扫一扫”", html)
        self.assertIn("扫描设备或说明书二维码", html)
        self.assertNotIn("请勿使用米家", backend + html + script)
        self.assertNotRegex(
            backend + script,
            r"https?://[^\"'\s]*(?:qrserver|quickchart|googleapis)",
        )
        plugin_tree = ast.parse(main)
        plugin_class = next(
            node
            for node in plugin_tree.body
            if isinstance(node, ast.ClassDef) and node.name == "MiHomeControlPlugin"
        )
        login_command = next(
            node
            for node in plugin_class.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "mihome_login"
        )
        login_source = ast.unparse(login_command)
        self.assertNotIn("client.login", login_source)
        self.assertNotIn("event.send", login_source)
        self.assertNotIn("qr_callback", login_source)

    def test_plugin_logging_uses_only_astrbot_logger(self):
        for path in ROOT.glob("*.py"):
            with self.subTest(path=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        self.assertFalse(any(
                            alias.name.split(".")[0] == "logging"
                            for alias in node.names
                        ))
                    elif isinstance(node, ast.ImportFrom):
                        self.assertNotEqual(
                            (node.module or "").split(".")[0], "logging",
                        )
                        if any(alias.name == "logger" for alias in node.names):
                            self.assertEqual(node.module, "astrbot.api")
                    elif isinstance(node, ast.Attribute):
                        self.assertNotIn(node.attr, ("getLogger", "basicConfig"))

    def test_upstream_logs_are_suppressed_before_api_use(self):
        for name in ("mihome_client.py", "_login_worker.py"):
            with self.subTest(path=name):
                tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
                guards = [
                    index for index, node in enumerate(tree.body)
                    if isinstance(node, ast.Expr)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "silence_mijiaapi_logs"
                ]
                if name == "mihome_client.py":
                    self.assertEqual(guards, [], "宿主进程不允许永久替换 SDK 日志")
                    source = ast.unparse(tree)
                    self.assertIn("call_private(mijiaAPI,", source)
                    self.assertIn("asyncio.to_thread(call_private, func,", source)
                    continue
                self.assertEqual(len(guards), 1)
                first_function = next(
                    index for index, node in enumerate(tree.body)
                    if isinstance(node, (ast.FunctionDef, ast.ClassDef))
                )
                self.assertLess(guards[0], first_function)

    def test_scene_tool_admin_check_uses_astrbot_event_only(self):
        tree = ast.parse(MAIN_PATH.read_text(encoding="utf-8"))
        plugin_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "MiHomeControlPlugin"
        )
        checker = next(
            node
            for node in plugin_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "_event_is_admin"
        )
        source = ast.unparse(checker)
        self.assertIn("event", source)
        self.assertIn("is_admin", source)
        self.assertNotIn("role", source)
        self.assertNotIn("message_obj", source)
        self.assertNotIn("sender", source)

    def test_plugin_page_metadata_and_version_contract(self):
        metadata = METADATA_PATH.read_text(encoding="utf-8")
        self.assertRegex(
            metadata,
            re.compile(r"^short_desc:\s*\S.+$", re.MULTILINE),
        )
        self.assertRegex(
            metadata,
            re.compile(
                r'^astrbot_version:\s*">=4\.26\.0"\s*$',
                re.MULTILINE,
            ),
        )
        changelog = CHANGELOG_PATH.read_text(encoding="utf-8")
        self.assertRegex(
            changelog,
            re.compile(r"^## \[v8\.1\.1\] - 2026-07-24$", re.MULTILINE),
        )

        tree = ast.parse(MAIN_PATH.read_text(encoding="utf-8"))
        imports = [
            alias.name
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module == "web_api"
            for alias in node.names
        ]
        self.assertIn("MiHomeWebAPI", imports)

        for locale in ("zh-CN", "en-US"):
            path = ROOT / ".astrbot-plugin" / "i18n" / f"{locale}.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("mihome", data["pages"])


if __name__ == "__main__":
    unittest.main()
