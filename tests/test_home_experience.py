"""Offline v8.4.0 tests. All cloud calls and message delivery use fake transports."""

import asyncio
import importlib
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from test_control_tools import PACKAGE, _Event, _Plugin, client_module as client, control_module

catalog = importlib.import_module(f"{PACKAGE}.device_catalog")
query = importlib.import_module(f"{PACKAGE}.home_query")
activity = importlib.import_module(f"{PACKAGE}.activity")
monitor = importlib.import_module(f"{PACKAGE}.home_monitor")


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = _Plugin()
        self.tools = control_module.MiHomeControlTools(self.plugin)
        self.cloud = self.plugin.client
        self.operations = [{"prop": "开关", "value": True}]

    async def run_batch(self):
        return await self.tools.control_device(_Event(), "客厅空调", self.operations, verify_state=True)

    async def test_invalid_request_does_not_consume_cooldown(self):
        self.cloud.preflight_properties.side_effect = [ValueError("range"), [None], [None]]
        self.assertIn("未下发", await self.run_batch())
        self.assertEqual(json.loads(await self.run_batch())["summary"]["success"], 1)
        self.assertIn("过于频繁", await self.run_batch())
        self.cloud.set_property.assert_awaited_once()

    async def test_recheck_only_mismatches_and_never_repeat_writes(self):
        self.operations.append({"prop": "温度", "value": 26})
        self.cloud.verify_property_states.side_effect = [["matched", "different"], ["different"]]
        plans = [SimpleNamespace(receipt={}), SimpleNamespace(receipt={})]
        self.cloud.preflight_properties.side_effect = [plans]
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as delay:
            output = json.loads(await self.run_batch())
            delay.assert_awaited_once()
        self.assertEqual(output["summary"]["different"], 1)
        self.assertEqual(output["summary"]["success"], 1)
        self.assertEqual(output["results"][1]["status"], "unconfirmed")
        self.assertEqual(plans[1].receipt["readback"], "different")
        self.assertEqual(len(self.cloud.verify_property_states.await_args.args[1]), 1)
        self.assertEqual(self.cloud.set_property.await_count, 2)

    async def test_uncertain_write_is_checked_but_never_resent(self):
        self.cloud.set_property.side_effect = client.MiHomeControlError("operation_outcome_unknown")
        output = json.loads(await self.run_batch())
        self.assertEqual(output["summary"]["matched"], 1)
        self.assertEqual(output["summary"]["unconfirmed"], 1)
        self.cloud.set_property.assert_awaited_once()

    async def test_delayed_state_converges(self):
        self.cloud.verify_property_states.side_effect = [["different"], ["matched"]]
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            output = json.loads(await self.run_batch())
        self.assertEqual(output["summary"]["matched"], 1)
        self.assertEqual(output["summary"]["success"], 1)
        self.cloud.set_property.assert_awaited_once()

    async def test_revocation_during_retry_stops_read_and_marks_unknown(self):
        self.cloud.verify_property_states.side_effect = [["different"]]
        async def revoke(_delay):
            self.plugin.config["control_tool"]["enable"] = False
        with patch.object(asyncio, "sleep", revoke):
            output = json.loads(await self.run_batch())
        self.assertEqual(output["summary"]["unavailable"], 1)
        self.assertEqual(output["summary"]["success"], 0)
        self.cloud.verify_property_states.assert_awaited_once()

    async def test_string_zero_and_numeric_did_strict_status(self):
        c = object.__new__(client.MiHomeClient)
        c.data_manager = MagicMock()
        c._api_lock = asyncio.Lock()
        c._login_status = "idle"
        c.api = SimpleNamespace(get_devices_prop=MagicMock())
        prop = SimpleNamespace(rw="rw", type="bool", method={"siid": 2, "piid": 1})
        c._prepare_device_sync = MagicMock(return_value=SimpleNamespace(
            model="plug", prop_list={"on": prop}))
        for code, expected in [("0", "matched"), (0, "matched"), (False, "unavailable"),
                               ("0.0", "unavailable"), (1, "unavailable")]:
            c.api.get_devices_prop.return_value = [{
                "did": 123, "siid": 2, "piid": 1, "code": code, "value": True,
            }]
            self.assertEqual(await c.verify_property_state(
                "123", "on", True, expected_model="plug"), expected)

    async def test_activity_omits_payload_and_identifiers(self):
        c = object.__new__(client.MiHomeClient)
        c.data_manager = MagicMock()
        payload = {"did": "secret-did", "in": ["secret-speech"]}
        await c._send_control(lambda _: {"code": 1}, payload, "secret-did", "播报")
        with self.assertRaises(client.MiHomeControlError):
            await c._send_control(lambda _: {"code": -1}, payload, "房间音箱", "播报")
        records = list(c.activity.records)
        self.assertEqual([r["status"] for r in records], ["failed", "gateway_accepted"])
        self.assertNotIn("secret", json.dumps(records))
        for _ in range(108):
            with c.activity.dispatch("卧室", "执行场景"):
                pass
        self.assertEqual(len(c.activity.records), 100)
        self.assertGreaterEqual(c.activity.records[0]["duration_ms"], 0)


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p = self.p = _Plugin()
        p.config["device_map"] = {"客厅主灯": "123", "客厅灯": "123", "书房灯": "456"}
        p.config["control_tool"]["allowed_devices"] = ["客厅主灯"]
        p.batch_lock = asyncio.Lock()
        p.client.api = object()
        p._device_catalog = lambda: catalog.DeviceCatalog(p.config, p.data_manager.load_state)
        p._readonly_tool_enabled = lambda: True
        p._render_readonly_status_by_alias = AsyncMock(return_value="开")

    async def test_suggestions_cannot_expand_white_list(self):
        result = query.candidates(self.p._device_catalog(), "帮我看看客厅的灯")
        self.assertIn("客厅主灯", result)
        self.assertIn("客厅灯", result)
        service = control_module.MiHomeControlTools(self.p)
        result = json.loads(await service.list_devices(_Event(), query="客厅的灯"))
        self.assertEqual([r["alias"] for r in result["devices"]], ["客厅主灯"])
        self.assertIn("白名单", await service.control_device(
            _Event(), "客厅的灯", [{"prop": "开关", "value": True}]))
        self.p.client.set_property.assert_not_called()

    async def test_per_device_failure_dedup_and_privacy(self):
        self.p._render_readonly_status_by_alias.side_effect = [ValueError("secret"), "开"]
        out = await query.batch_status(self.p, _Event(), "全部", tool=True)
        self.assertIn("读取失败", out)
        self.assertIn("书房灯 · 开", out)
        self.assertNotIn("secret", out)
        self.assertEqual(self.p._render_readonly_status_by_alias.await_count, 2)

    async def test_reject_unauthorized_missing_and_changed_mapping(self):
        self.assertIn("管理员", await query.batch_status(self.p, _Event(False), "灯", tool=True))
        self.assertIn("精确别名", await query.batch_status(self.p, _Event(), "客厅灯,不存在"))
        self.p._render_readonly_status_by_alias.assert_not_awaited()
        async def change(*args, **kwargs):
            self.p.config["device_map"]["客厅灯"] = "999"
            return "secret"
        self.p._render_readonly_status_by_alias.side_effect = change
        self.assertNotIn("secret", await query.batch_status(self.p, _Event(), "灯"))

    async def test_pagination(self):
        self.p.config["device_map"] = {f"灯{i}": str(i) for i in range(10)}
        self.assertIn("下一页", await query.batch_status(self.p, _Event(), "灯"))
        self.assertEqual(self.p._render_readonly_status_by_alias.await_count, 8)
        self.assertIn("灯9", await query.batch_status(self.p, _Event(), "灯", 2))


class MonitoringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = p = _Plugin()
        p.config["device_map"] = {"空调": "didA", "温度计": "didB"}
        p._device_catalog = lambda: catalog.DeviceCatalog(p.config, p.data_manager.load_state)
        p.data_manager.update_state = lambda **kw: p.state.update(kw) is None
        self.admins = ["123"]
        p.context = SimpleNamespace(get_config=lambda: {"admins_id": self.admins},
                                    send_message=AsyncMock(return_value=True))
        self.event = SimpleNamespace(admin=True, is_private_chat=lambda: True,
                                     unified_msg_origin="qq:FriendMessage:123", get_sender_id=lambda: "123")
        self.online = {"didA": False, "didB": True}
        p.client = SimpleNamespace(
            _login_status="idle", _api_lock=asyncio.Lock(), api=object(),
            account_fingerprint=lambda: "test", activity=activity.Activity(),
            read_presence=AsyncMock(side_effect=lambda _: self.online.copy()),
            read_health=AsyncMock(return_value={"issues": ["低电量 18%"], "checked": 1, "supported": 1}),
        )
        self.target = {"origin": self.event.unified_msg_origin, "user": "123", "account": "test"}
        self.mon = monitor.HomeMonitor(p)
        self.p.state["home_subscription"] = self.target
        event = SimpleNamespace(MessageChain=lambda: SimpleNamespace(message=lambda text: text))
        mods = patch.dict(sys.modules, {"astrbot.api.event": event})
        mods.start()
        self.addCleanup(mods.stop)

    async def test_offline_requires_repeated_observation_and_recovers(self):
        await self.mon.tick()
        self.p.context.send_message.assert_not_awaited()
        self.mon.offline_since["didA"] -= monitor.INTERVAL
        await self.mon.tick()
        await self.mon.tick()
        self.p.context.send_message.assert_awaited_once()
        dest, text = self.p.context.send_message.await_args.args
        self.assertEqual(dest, "qq:FriendMessage:123")
        self.assertIn("空调", text)
        self.assertNotIn("didA", text)
        self.online["didA"] = True
        await self.mon.tick()
        self.assertFalse(self.mon.sent_offline)

    async def test_unknown_not_offline_and_failed_send_retried(self):
        self.online["didA"] = None
        await self.mon.tick()
        self.assertFalse(self.mon.offline_since)
        self.online["didA"] = False
        await self.mon.tick()
        self.mon.offline_since["didA"] -= monitor.INTERVAL
        self.p.context.send_message.side_effect = [False, True]
        await self.mon.tick()
        await self.mon.tick()
        self.assertEqual(self.p.context.send_message.await_count, 2)

    async def test_auth_expired_notified_once_until_recovered(self):
        read = self.p.client.read_presence
        read.side_effect = [client.MiHomeAuthError("login_expired"),
                            client.MiHomeAuthError("login_expired"), self.online,
                            client.MiHomeAuthError("login_expired")]
        for _ in range(4):
            await self.mon.tick()
        self.assertEqual(self.p.context.send_message.await_count, 2)
        self.assertIn("登录已失效", self.p.context.send_message.await_args.args[1])

    async def test_revoke_admin_during_scan(self):
        async def revoke(_):
            self.admins.clear()
            raise client.MiHomeAuthError("login_expired")
        self.p.client.read_presence.side_effect = revoke
        await self.mon.tick()
        self.p.context.send_message.assert_not_awaited()

    async def test_private_only_session_and_lifecycle(self):
        self.p.state.clear()
        self.mon.start()
        self.assertIsNone(self.mon.task)
        self.event.is_private_chat = lambda: False
        self.assertIn("仅支持", await self.mon.configure(self.event, "开启"))
        self.event.is_private_chat = lambda: True
        self.event.unified_msg_origin = "qq:GroupMessage:123"
        self.assertIn("可验证", await self.mon.configure(self.event, "开启"))
        self.event.unified_msg_origin = self.target["origin"]
        await self.mon.configure(self.event, "开启")
        task = self.mon.task
        await self.mon.configure(self.event, "开启")
        self.assertIs(self.mon.task, task)
        await self.mon.configure(self.event, "关闭")
        self.assertTrue(task.done())
        self.assertIsNone(self.mon.subscription())

    async def test_history_isolated_from_other_account(self):
        await self.mon.tick()
        self.assertIn("低电量", monitor.summarize(self.mon.report()))
        self.p.client.api = object()
        self.p.client.account_fingerprint = lambda: "different"
        self.assertIsNone(self.mon.subscription())
        self.assertNotIn("低电量", monitor.summarize(self.mon.report()))

    async def test_change_notifications_and_visibility(self):
        spec = {"spec_type": "sample", "properties": [{"name": "on", "rw": "r"}]}
        device = SimpleNamespace(_miot_spec_metadata=spec)
        self.p.client.activity.observe("didA", device)
        await self.mon.tick()
        spec["properties"][0]["rw"] = "rw"
        spec["actions"] = [{"name": "stop", "in": []}]
        self.p.client.activity.observe("didA", device)
        self.p.client.activity.observe("didA", device)
        await self.mon.tick()
        await self.mon.tick()
        self.p.context.send_message.assert_awaited_once()
        report = self.mon.report()
        self.assertIn("新增", report["changes"][0]["detail"])
        self.assertIn("变更", report["changes"][0]["detail"])
        self.assertNotIn("didA", json.dumps(report))
        self.assertNotIn("FriendMessage", json.dumps(report))

    async def test_health_strictly_filters_routed_values(self):
        c = object.__new__(client.MiHomeClient)
        c.data_manager = MagicMock()
        c._login_status = "idle"
        c._api_lock = asyncio.Lock()
        props = [{"name": key, "short_name": key, "type": "uint", "rw": "r",
                  "method": {"siid": 2, "piid": i}} for i, key in enumerate(
                      ("battery-level", "fault", "wifi-password"), 1)]
        device = SimpleNamespace(did="123", _miot_spec_metadata={"properties": props})
        c._prepare_device_sync = MagicMock(return_value=device)
        c.api = SimpleNamespace(get_devices_prop=MagicMock(return_value=[
            {"did": 123, "siid": 2, "piid": 1, "value": 15, "code": "0"},
            {"did": "123", "siid": 2, "piid": 2, "value": 6, "code": 0},
            {"did": "456", "siid": 2, "piid": 2, "value": 7, "code": 0},
        ]))
        result = await c.read_health("123")
        self.assertEqual(len(c.api.get_devices_prop.call_args.args[0]), 2)
        self.assertEqual(result["issues"], ["低电量 15%", "设备故障码 6"])
        c.api.get_devices_prop.return_value *= 2
        self.assertFalse((await c.read_health("123"))["issues"])
