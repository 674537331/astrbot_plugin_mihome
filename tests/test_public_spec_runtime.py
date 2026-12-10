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
from unittest.mock import patch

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

    devices = []
    for did, model, fixture in (
        ("plug", "cuco.plug.v3", "cuco-plug-v3.json"),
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

    def cloud_request(uri, payload):
        requests.append((uri, payload))
        if uri == "/miotspec/prop/set":
            return [{**payload["params"][0], "code": 1}]
        if uri == "/miotspec/prop/get":
            return [{**item, "code": 0, "value": True} for item in payload["params"]]
        if uri == "/miotspec/action":
            return {**payload["params"], "code": 0}
        if uri == "/v2/user/statistics":
            return [{"time": int(time.time()) - 60, "value": "[3.2]"}]
        raise AssertionError(uri)

    client.api._request = cloud_request
    outcome = await client.control_power("plug", True, "插座")
    assert outcome is client_module.ControlOutcome.ACCEPTED
    assert states["last_control_status"] == "gateway_accepted"
    assert requests[-1][1]["params"][0] == {"did": "plug", "siid": 2, "piid": 1, "value": True}

    assert (await client.get_device_props("plug", ["on"]))["readable"] == {"on": "True"}
    assert (await client.get_status_snapshot("plug"))["states"] == {"on": "True"}

    assert (await client.broadcast_text("speaker", "测试播报")) is client_module.ControlOutcome.CONFIRMED
    assert requests[-1] == ("/miotspec/action", {"params": {"did": "speaker", "siid": 7, "aiid": 3, "in": ["测试播报"]}})
    speaker = client._prepare_device_sync("speaker")
    assert speaker.prop_list["mute"].method == {"siid": 2, "piid": 2}
    assert speaker.prop_list["microphone-mute"].method == {"siid": 4, "piid": 1}

    energy = await client.get_cloud_energy_history("energy", 30)
    assert energy["points"][0]["value"] == 3.2
    assert requests[-1][0] == "/v2/user/statistics"
    assert requests[-1][1]["key"] == "7.1"
    await client.terminate()


if __name__ == "__main__":
    asyncio.run(exercise_runtime(Path(sys.argv[1])))
