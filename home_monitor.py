"""Optional private admin alerts and on-demand, read-only home diagnostics."""

import asyncio
import contextvars
import time

from astrbot.api import logger

from .activity import timestamp
from .mihome_client import MiHomeAuthError, MiHomeClientError

INTERVAL = 600
PROBES_PER_PASS = 8
MAX_DEVICES = 128
MAX_AGE = 6 * 3600


class HomeMonitor:
    def __init__(self, plugin):
        self.plugin = plugin
        self.client = plugin.client
        self.task = None
        self.lock = asyncio.Lock()
        self._reset()

    def _reset(self):
        self.session = self.client.api
        self.target = None
        self.samples = {}
        self.online = {}
        self.checked_at = ""
        self.cursor = 0
        self.sent_offline = set()
        self.offline_since = {}
        self.auth_notified = False
        self.last_change = 0
        self.last_error = ""

    def _aliases(self):
        if self.session is not self.client.api:
            self._reset()
        by_did = self.plugin._device_catalog().aliases_by_did()
        return {did: names[0] for did, names in by_did.items()}

    def _authorized(self, target):
        if not isinstance(target, dict):
            return False
        account = self.client.account_fingerprint()
        user, origin = target.get("user"), target.get("origin")
        if (not account or account != target.get("account") or not isinstance(user, str)
                or not user or not isinstance(origin, str) or len(origin) > 512):
            return False
        parts = origin.split(":", 2)
        if len(parts) != 3 or not parts[0] or parts[1:] != ["FriendMessage", user]:
            return False
        try:
            admins = self.plugin.context.get_config().get("admins_id", [])
            return isinstance(admins, (tuple, list)) and user in {str(x) for x in admins}
        except Exception:
            return False

    def subscription(self):
        target = self.plugin.data_manager.load_state().get("home_subscription")
        return target if self._authorized(target) else None

    def start(self):
        if self.subscription() and (self.task is None or self.task.done()):
            # A periodic task must not retain the chat event or its configuration snapshot.
            self.task = asyncio.create_task(self._loop(), context=contextvars.Context())

    async def stop(self):
        task, self.task = self.task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._reset()

    async def configure(self, event, action):
        if not self.plugin._event_is_admin(event) or not event.is_private_chat():
            return "仅支持 AstrBot 管理员在私聊中管理提醒。"
        if action not in ("开启", "关闭"):
            status = "已开启" if self.subscription() else "未开启"
            return (f"米家提醒{status}。私聊发送 /米家提醒 开启 或 /米家提醒 关闭。"
                    "开启后替换当前接收人，每 10 分钟检查离线、登录和能力变化。")
        target = {}
        if action == "开启":
            target = {"origin": event.unified_msg_origin, "user": str(event.get_sender_id()),
                      "account": self.client.account_fingerprint()}
            if not self._authorized(target):
                return "请先登录米家，并使用可验证的管理员私聊会话。"
            if target == self.subscription():
                self.start()
                return "当前私聊已经开启米家提醒。"
        if not self.plugin.data_manager.update_state(home_subscription=target):
            return "提醒设置保存失败，请检查数据目录权限。"
        await self.stop()
        if target:
            self.start()
            return "已绑定本私聊。每 10 分钟检查一次，持续离线、登录失效和能力变化会私聊提醒。"
        return "已关闭米家提醒并移除接收人。"

    def report(self):
        aliases = self._aliases()
        rows = []
        for did, alias in list(aliases.items())[:MAX_DEVICES]:
            online = self.online.get(did)
            row = {"device": alias, "online": online, "issues": [], "sample": ""}
            sample = self.samples.get(did)
            if online is False:
                row["issues"] = ["离线"]
            elif sample and time.monotonic() - sample["stamp"] <= MAX_AGE:
                row["issues"] = sample["issues"]
                row["sample"] = sample["time"]
                if not sample["supported"]:
                    row["note"] = "无可读电量或故障项"
                elif sample["checked"] < sample["supported"]:
                    row["note"] = "部分指标不可用"
            else:
                row["note"] = "指标暂不可用" if sample else "尚未检查指标"
            rows.append(row)
        return {
            "enabled": bool(self.subscription()), "checked_at": self.checked_at,
            "error": self.last_error, "total": len(aliases), "devices": rows,
            "changes": self.client.activity.visible_changes(aliases),
            "records": list(self.client.activity.records),
        }

    async def scan(self, *, background=False):
        if self.lock.locked():
            raise MiHomeClientError("检查正在进行中")
        async with self.lock:
            aliases = self._aliases()
            session = self.client.api
            dids = list(aliases)[:MAX_DEVICES]
            online = await self.client.read_presence(set(dids))
            eligible = [did for did in dids if did in online and online[did] is not False]
            samples = {did: self.samples[did] for did in eligible if did in self.samples}
            deadline = time.monotonic() + 35
            for _ in range(min(PROBES_PER_PASS, len(eligible))):
                if time.monotonic() >= deadline or (background and self.client._api_lock.locked()):
                    break
                if session is not self.client.api or (background and self.target != self.subscription()):
                    raise MiHomeAuthError("session_changed")
                did = eligible[self.cursor % len(eligible)]
                self.cursor += 1
                try:
                    result = await self.client.read_health(did)
                    samples[did] = dict(result, time=timestamp(), stamp=time.monotonic())
                except MiHomeAuthError:
                    raise
                except Exception as exc:
                    samples.pop(did, None)
                    logger.debug("[MiHome] 设备异常检查不可用：%s", type(exc).__name__)
                await asyncio.sleep(0)
            if session is not self.client.api or aliases != self._aliases():
                raise MiHomeAuthError("session_changed")
            self.online, self.samples = online, samples
            self.checked_at = timestamp()
            self.last_error = ""
            return self.report()

    async def _send(self, target, message):
        from astrbot.api.event import MessageChain

        if (self.session is not self.client.api or target != self.subscription()
                or self.client._login_status != "idle"):
            return False
        async with asyncio.timeout(20):
            return bool(await self.plugin.context.send_message(
                target["origin"], MessageChain().message("米家提醒\n" + message),
            ))

    async def tick(self):
        aliases = self._aliases()
        target = self.subscription()
        if not target or self.client._login_status != "idle" or self.client._api_lock.locked():
            return
        if self.target != target:
            self.target = target
            self.last_change = self.client.activity.sequence
            self.offline_since.clear()
            self.sent_offline.clear()
            self.auth_notified = False
        try:
            report = await self.scan(background=True)
        except MiHomeAuthError as exc:
            if str(exc) in ("login_expired", "login_required"):
                self.last_error = "登录已失效，请在管理页重新授权。"
                if not self.auth_notified:
                    self.auth_notified = await self._send(target, self.last_error)
            return
        self.auth_notified = False
        now = time.monotonic()
        current = {did for did, value in self.online.items() if value is False and did in aliases}
        self.sent_offline.intersection_update(
            did for did in aliases if self.online.get(did) is not True
        )
        self.offline_since = {did: self.offline_since.get(did, now) for did in current}
        due = sorted(did for did, since in self.offline_since.items()
                     if now - since >= INTERVAL and did not in self.sent_offline)
        changes = [row for row in reversed(report["changes"]) if row["id"] > self.last_change]
        lines = []
        if due:
            names = "、".join(aliases[did][:48] for did in due[:10])
            lines.append(f"持续离线 {len(due)} 台：{names}" + (" 等" if len(due) > 10 else ""))
        if changes:
            lines.extend(f"{r['device'][:48]} 能力变化：{r['detail'][:160]}" for r in changes[:3])
            if len(changes) > 3:
                lines.append(f"共 {len(changes)} 条变化，请查看管理页。")
        if lines and await self._send(target, "\n".join(lines)):
            self.sent_offline.update(due)
            if changes:
                self.last_change = changes[-1]["id"]

    async def _loop(self):
        while self.subscription():
            try:
                await self.tick()
            except Exception as exc:
                self.last_error = "检查或通知未完成，下轮重试。"
                logger.warning("[MiHome] 提醒任务未完成：%s", type(exc).__name__)
            await asyncio.sleep(INTERVAL)


def summarize(report):
    rows = report["devices"]
    issues = [row for row in rows if row["issues"]]
    unknown = sum(row["online"] is None for row in rows)
    measured = sum(bool(row["sample"]) and not row.get("note") for row in rows)
    lines = [f"米家异常汇总 · {report['checked_at']}",
             f"检查 {len(rows)}/{report['total']} 台，在线状态未知 {unknown} 台，"
             f"有完整电量或故障读数 {measured} 台。"]
    for row in issues[:18]:
        lines.append(f"{row['device']} · {'、'.join(row['issues'])} {row['sample']}".strip())
    if not issues:
        lines.append("已读取的指标未发现异常。")
    if len(issues) > 18:
        lines.append(f"共 {len(issues)} 台异常，详见米家管理。")
    lines.append("每轮最多检查 8 台的电量与故障，轮换采样，未读到的指标不作判断。")
    return "\n".join(lines)
