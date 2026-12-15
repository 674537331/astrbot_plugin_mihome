"""面向管理员的批量只读查询。解析结果不进入控制入口。"""

import re
import time

from .device_catalog import find_aliases
from .mihome_client import MiHomeAuthError

PAGE_SIZE = 8


def candidates(catalog, query: str) -> str:
    if not isinstance(query, str) or not 0 < len(query.strip()) <= 100:
        return "请输入 1–100 字的设备名称、房间或类别。"
    aliases = find_aliases(catalog, query)
    if not aliases:
        return "未找到匹配的已配置别名。"
    suffix = "，请缩小范围" if len(aliases) > 20 else ""
    return (f"匹配 {len(aliases)} 个别名{suffix}：{'、'.join(aliases[:20])}。"
            "仅供查找。如有多个候选，请先确认精确别名。")


async def batch_status(plugin, event, query: str, page: int = 1, *, tool=False) -> str:
    def permitted():
        return plugin._event_is_admin(event) and (not tool or plugin._readonly_tool_enabled())

    if not permitted():
        return "批量查询仅限管理员，调用工具还需开启米家只读 Tool。"
    if type(page) is not int or page < 1 or not isinstance(query, str) or len(query) > 512:
        return "请使用正整数页码，查询内容不超过 512 字。"
    if plugin.batch_lock.locked():
        return "已有设备批量查询正在执行，请稍后再试。"
    async with plugin.batch_lock:
        catalog = plugin._device_catalog()
        terms = re.split("[,，、]", query.strip())
        if len(terms) > 1:
            aliases = [name.strip() for name in terms]
            if any(name not in catalog.device_map for name in aliases):
                return "多个设备请用逗号分隔已配置的精确别名，可先用 /米家查找。"
        else:
            aliases = find_aliases(catalog, query)
        unique = {}
        for alias in aliases:
            unique.setdefault(catalog.device_map[alias], alias)
        start = (page - 1) * PAGE_SIZE
        entries = list(unique.items())[start:start + PAGE_SIZE]
        if not entries:
            return "本页没有匹配的设备，请检查别名、类别或页码。"
        session = plugin.client.api
        lines = [f"米家实时状态 · 共 {len(unique)} 台 · 第 {page} 页"]
        deadline = time.monotonic() + 45

        def current():
            return (permitted() and session is plugin.client.api
                    and plugin._device_catalog().device_map == catalog.device_map)

        for did, alias in entries:
            if not current():
                return "权限、账号或设备映射已变更，请重新查询。"
            if time.monotonic() >= deadline:
                lines.append(f"{alias} · 本次查询时间不足，未读取")
                continue
            try:
                result = await plugin._render_readonly_status_by_alias(
                    alias, allow_dynamic=True, compact=True,
                )
            except MiHomeAuthError:
                return "米家登录已失效，请在管理页重新授权。"
            except Exception:
                result = "读取失败，请稍后重试"
            lines.append(f"{alias} · {result[:240]}")
        if not current():
            return "权限、账号或设备映射已变更，请重新查询。"
        if start + PAGE_SIZE < len(unique):
            lines.append(f"下一页：/米家批量 {query.strip() or '全部'} #{page + 1}")
        return "\n".join(lines)
