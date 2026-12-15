"""Exercise public official fixtures through real SDK objects in a fresh process."""

import asyncio
import importlib
import importlib.metadata
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "miot-v2"


def test_official_fixtures_validate_through_production_runtime(tmp_path):
    # Other repository tests substitute modules in sys.modules during collection.
    for dependency in ("AstrBot", "mijiaAPI"):
        try:
            importlib.metadata.version(dependency)
        except importlib.metadata.PackageNotFoundError:
            pytest.skip(f"{dependency} is not installed")
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(tmp_path)],
        cwd=ROOT, env={**os.environ, "ASTRBOT_ROOT": str(tmp_path)},
        capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def exercise_runtime(scratch):
    import httpx
    from astrbot.api import AstrBotConfig

    sys.path.insert(0, str(ROOT))
    worker = importlib.import_module("_spec_worker_v2")
    package = types.ModuleType("mihome_public_spec_test")
    package.__path__ = [str(ROOT)]
    sys.modules[package.__name__] = package
    client_module = importlib.import_module(f"{package.__name__}.mihome_client")
    tools = importlib.import_module(f"{package.__name__}.control_tools")
    storage = importlib.import_module(f"{package.__name__}._auth_storage")
    main = importlib.import_module(f"{package.__name__}.main")

    # The old config is read by the real host before the plugin resolves it.
    schema = json.loads((ROOT / "_conf_schema.json").read_bytes())
    conf_path = scratch / "legacy-config.json"
    conf_path.write_text('{"enable_scene_tool":true,"scene_tool_admin_only":false}')
    config = AstrBotConfig(config_path=str(conf_path), schema=schema)
    assert tools.scene_tool_settings(config) == {"enable": True, "admin_only": False}

    auth_path = scratch / "auth.json"
    auth_path.write_text(json.dumps({
        "ua": "test", "ssecurity": "test", "userId": "1", "cUserId": "2", "serviceToken": "test",
    }))
    states = {}
    client = client_module.MiHomeClient(types.SimpleNamespace(
        auth_storage_is_secure=lambda: True, get_auth_path=lambda: str(auth_path),
        auth_exists=auth_path.is_file, load_state=lambda: states.copy(),
        update_state=lambda **values: states.update(values) is None,
    ))
    account = client.account_fingerprint()
    original_auth = auth_path.read_bytes()
    with patch.object(storage.os, "replace", side_effect=OSError("persistence test")):
        with pytest.raises(OSError):
            client.api._save_auth_data()
    assert auth_path.read_bytes() == original_auth
    assert not list(scratch.glob(".auth-*.tmp"))
    client.api._save_auth_data()
    assert json.loads(auth_path.read_bytes())["userId"] == "1"
    assert client.account_fingerprint() == account

    # Drive the pinned SDK's refresh flow without sending account requests.
    api = client.api
    api._available_cache = False
    api._available_cache_time = int(time.time())
    old_session = api.session
    location = "https://example.invalid/refresh"
    calls = []

    def refresh_request(session, url, *, timeout, headers=None):
        calls.append(url)
        assert timeout == client_module.HTTP_REQUEST_TIMEOUT
        if url == api.service_login_url:
            assert "deviceId=" in headers["Cookie"] and "pass_o=" in headers["Cookie"]
            response = {"code": 0, "location": location, "ssecurity": "refreshed"}
            return types.SimpleNamespace(status_code=200, text=json.dumps(response))
        assert url == location and session is old_session
        session.cookies.set("serviceToken", "refreshed-token")
        return types.SimpleNamespace(status_code=200, text="ok")

    with patch.object(client_module.requests.Session, "get", autospec=True, side_effect=refresh_request), \
            patch.object(old_session, "close", wraps=old_session.close) as close:
        assert api._refresh_token()["ssecurity"] == "refreshed"
        close.assert_called_once()
    assert calls == [api.service_login_url, location]
    assert api.session is not old_session and api.session._astrbot_timeout_configured
    assert json.loads(auth_path.read_bytes())["serviceToken"] == "refreshed-token"
    assert client.account_fingerprint() == account

    plugin = object.__new__(main.MiHomeControlPlugin)
    plugin.data_manager = types.SimpleNamespace(load_state=Mock(return_value={
        "did_to_model": {"air": "viomi.aircondition.y71", "vacuum": "xiaomi.vacuum.ov21cn"},
    }))
    plugin.config = {"device_map": {"客厅": "one", "客厅 音箱": "two"}}
    plugin._event_is_admin = lambda event: True
    plugin._broadcast_by_alias = AsyncMock(return_value="播报结果")
    for argument in ("客厅 音箱", '"客厅 音箱"'):
        message = """It's 8pm.  Quote: "tonight"""
        event = types.SimpleNamespace(message_str=f"/米家播报 {argument} {message}", plain_result=str)
        assert [result async for result in plugin.mihome_broadcast(event)] == ["播报结果"]
        plugin._broadcast_by_alias.assert_awaited_with("客厅 音箱", message)

    plugin.config = {"device_map": {"客厅空调": "air", "扫地机": "vacuum"}}
    plugin.action_alias = {"开": True, "关": False}
    confirmed = client_module.ControlOutcome.CONFIRMED
    plugin.client = types.SimpleNamespace(
        api=object(),
        set_property_reviewed=AsyncMock(return_value=(confirmed, "matched")),
        set_property=AsyncMock(return_value=confirmed),
        run_action=AsyncMock(return_value=confirmed),
        get_device_capabilities=AsyncMock(
            return_value={"actions": ["example-action", "execute-text-directive"]},
        ),
        get_login_status=AsyncMock(return_value={
            "auth_exists": None, "credential_storage_error": "请检查目录权限",
            "last_login_error": "历史登录异常", "last_shared_error": "",
            "last_control_device": "", "last_control_status": "unknown",
        }),
    )
    for message in ("/米家控制 客厅空调 开", "/米家控制 客厅空调 温度 26", "/米家控制 扫地机 开始清扫"):
        event = types.SimpleNamespace(message_str=message, plain_result=str)
        assert "云端确认" in [reply async for reply in plugin.control_mihome_device(event)][-1]
    plugin.client.get_device_capabilities.assert_not_awaited()
    writes = plugin.client.set_property_reviewed.await_args_list
    assert [call.args for call in writes] == [
        ("air", None, True, "客厅空调"), ("air", "target_temperature", 26, "客厅空调"),
    ]
    assert all(call.kwargs["authorization_guard"]() for call in writes)
    assert all(call.kwargs["expected_model"] == "viomi.aircondition.y71" for call in writes)
    assert plugin.client.run_action.await_count == 1
    event = types.SimpleNamespace(message_str="/米家控制 扫地机 example-action", plain_result=str)
    assert "云端确认" in [reply async for reply in plugin.control_mihome_device(event)][-1]
    plugin.client.get_device_capabilities.assert_awaited_once_with("vacuum", include_action_aliases=True)
    assert plugin.client.run_action.await_args.args == ("vacuum", "example-action", "扫地机")
    assert plugin.client.run_action.await_args.kwargs["authorization_guard"]()
    event.message_str = "/米家控制 扫地机 execute-text-directive"
    assert "不支持" in [reply async for reply in plugin.control_mihome_device(event)][-1]
    assert plugin.client.run_action.await_count == 2
    report = [reply async for reply in plugin.mihome_status(event)][-1]
    assert "无法确认" in report and "请检查目录权限" in report and "历史登录异常" not in report

    await exercise_device_catalog(main, plugin)

    devices = []
    for did, model, fixture in (
        ("101", "cuco.plug.v3", "cuco-plug-v3.json"),
        ("speaker", "xiaomi.wifispeaker.oh2p", "xiaomi-oh2p.json"),
        ("energy", "lumi.acpartner.mcn04", "lumi-mcn04.json"),
    ):
        document = json.loads((FIXTURES / fixture).read_bytes())
        urn = document["type"]
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=document))) as http:
            worker.write_spec(urn, scratch, worker.fetch_spec(urn, client=http))
        devices.append({"did": did, "model": model, "spec_type": urn})
    client.api.get_devices_list = lambda: devices
    requests = []
    property_reply = {"did": 101, "value": True}
    batch_reply = None

    def cloud_request(uri, payload):
        requests.append((uri, payload))
        if uri == "/miotspec/prop/set":
            return [{**payload["params"][0], "code": 1}]
        if uri == "/miotspec/prop/get":
            if batch_reply is not None:
                return batch_reply
            return [{**item, "code": 0, **property_reply} for item in payload["params"]]
        if uri == "/miotspec/action":
            return {**payload["params"], "code": 0}
        if uri == "/v2/user/statistics":
            return [{"time": int(time.time()) - 60, "value": "[3.2]"}]
        raise AssertionError(uri)

    client.api._request = cloud_request
    outcome = await client.control_power("101", True, "插座")
    assert outcome is client_module.ControlOutcome.ACCEPTED
    assert states["last_control_status"] == "gateway_accepted"
    assert requests[-1][1]["params"][0] == {"did": "101", "siid": 2, "piid": 1, "value": True}

    assert (await client.get_device_props("101", ["on"]))["readable"] == {"on": "True"}
    assert (await client.get_status_snapshot("101"))["states"] == {"on": "True"}
    assert await client.verify_property_state("101", "on", True, expected_model="cuco.plug.v3") == "matched"
    property_reply["piid"] = True
    assert await client.verify_property_state("101", "on", True, expected_model="cuco.plug.v3") == "unavailable"
    property_reply.clear()
    property_reply.update(did="101", value=False)
    assert await client.verify_property_state("101", "on", True, expected_model="cuco.plug.v3") == "different"
    property_reply["value"] = None
    assert await client.verify_property_state("101", "on", True, expected_model="cuco.plug.v3") == "unavailable"

    batch_reply = [
        {"did": 101, "siid": 13, "piid": 1, "code": 0, "value": True},
        {"did": "101", "siid": 2, "piid": 1, "code": 0, "value": True},
    ]
    wanted = [("on", True), ("indicator_light_on", False)]
    plans = await client.preflight_properties(
        "101", [{"property": prop, "value": value} for prop, value in wanted],
        expected_model="cuco.plug.v3",
    )
    targets = [(prop, value, plan) for (prop, value), plan in zip(wanted, plans)]
    before = len(requests)
    assert await client.verify_property_states(
        "101", targets, expected_model="cuco.plug.v3", authorization_guard=lambda: False,
    ) == ["unavailable", "unavailable"]
    assert len(requests) == before
    assert await client.verify_property_states(
        "101", targets, expected_model="cuco.plug.v3",
    ) == ["matched", "different"]
    assert len(requests) == before + 1
    assert requests[-1] == ("/miotspec/prop/get", {"datasource": 1, "params": [
        {"did": "101", "siid": 2, "piid": 1}, {"did": "101", "siid": 13, "piid": 1},
    ]})
    batch_reply = None

    capabilities = await client.get_device_capabilities("101")
    assert "on_2" in capabilities["writable"] and "switch_on" not in capabilities["all_props"]
    assert "on_13" in capabilities["writable"] and "indicator_light_on" not in capabilities["all_props"]
    all_actions = await client.get_device_capabilities("101", include_action_aliases=True)
    assert set(capabilities["actions"]) < set(all_actions["actions"])

    assert (await client.broadcast_text("speaker", "测试播报")) is client_module.ControlOutcome.CONFIRMED
    assert requests[-1] == ("/miotspec/action", {"params": {"did": "speaker", "siid": 7, "aiid": 3, "in": ["测试播报"]}})
    speaker = client._prepare_device_sync("speaker")
    assert speaker.prop_list["mute"].method == {"siid": 2, "piid": 2}
    assert speaker.prop_list["microphone-mute"].method == {"siid": 4, "piid": 1}

    assert "测试播报" not in json.dumps(list(client.activity.records), ensure_ascii=False)
    assert client.activity.records[0]["operation"] == "文本播报"
    assert set(await client.read_presence({"101", "speaker"})) == {"101", "speaker"}
    assert (await client.read_health("101"))["checked"] >= 0
    assert "101" in client.activity.baselines
    energy = await client.get_cloud_energy_history("energy", 30)
    assert energy["points"][0]["value"] == 3.2
    assert requests[-1][0] == "/v2/user/statistics"
    assert requests[-1][1]["key"] == "7.1"
    await client.terminate()
    assert not client.activity.records and not client.activity.baselines


async def exercise_device_catalog(main, plugin):
    urn = json.loads((FIXTURES / "cuco-plug-v3.json").read_bytes())["type"]
    panel_urn = "urn:miot-spec-v2:device:switch:0000A003:example-panel:1"
    legacy_map = '{"插座":101,"备用别名":101,"走廊面板":"panel","走廊按键":"panel","移除":"old"," 移除 ":""}'
    plugin.config = {
        "device_map": legacy_map,
        "device_category_map": {"备用别名": "开关类别", "走廊面板": "开关类别"},
        "enable_readonly_tool": True,
        "control_tool": {"enable": True, "allowed_devices": ["插座", "走廊按键"]},
    }
    load_state = plugin.data_manager.load_state
    load_state.return_value = {
        "did_to_name": {"101": "云端插座", "panel": "云端面板"},
        "did_to_model": {"101": "cuco.plug.v3", "panel": "example.panel"},
        "did_to_spec_type": {"101": urn, "panel": panel_urn},
    }

    api = main.MiHomeWebAPI(plugin)
    load_state.reset_mock()
    web = json.loads((await api.get_devices()).body)
    load_state.assert_called_once()
    rows = {row["did"]: row for row in web["devices"]}
    assert set(rows) == {"101", "panel"}
    assert rows["101"]["name"] == "云端插座" and rows["101"]["has_spec_urn"]
    assert rows["101"]["aliases"] == ["备用别名", "插座"]
    assert rows["101"]["mappings"][0] == {
        "alias": "备用别名", "category": "开关类别", "effective_category": "插座类别",
    }
    assert rows["panel"]["suggested_category"] == "开关类别"
    assert rows["panel"]["mappings"][0]["effective_category"] == "无类别"

    event = types.SimpleNamespace(message_str="/米家帮助 备用别名", plain_result=str)
    help_text = "\n".join([reply async for reply in plugin.mihome_control_help(event)])
    assert "/米家控制 备用别名 开" in help_text and "上电状态" in help_text
    readonly = await plugin.list_configured_mihome_aliases_tool(event)
    assert "备用别名 (云端名: 云端插座) [类别: 插座类别]" in readonly
    assert "不开放给普通只读" in await plugin._render_readonly_status_by_alias("走廊按键")

    control = main.MiHomeControlTools(plugin)
    load_state.reset_mock()
    listed = json.loads(await control.list_devices(event))["devices"]
    load_state.assert_called_once()
    assert [row["alias"] for row in listed] == ["插座", "走廊按键"]
    assert listed[0]["category"] == "插座类别" and listed[0]["spec_identity"] == "synced"
    assert listed[1]["category"] == "无类别" and not listed[1]["direct_control_supported"]
    plugin.client.set_property.reset_mock()
    rejected = await control.control_device(event, "备用别名", [{"prop": "on", "value": False}])
    assert "白名单" in rejected
    plugin.client.set_property.assert_not_awaited()
    assert plugin.config["device_map"] == legacy_map


if __name__ == "__main__":
    asyncio.run(exercise_runtime(Path(sys.argv[1])))
